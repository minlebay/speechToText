"""Проверка и установка обновлений Voice2Text через GitHub Releases.

Модуль не зависит от Qt: проверка, скачивание и установка .deb выполняются
в фоновом потоке, а UI получает события через сигналы приложения.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

from voice2text import __version__
from voice2text.winapi import IS_WINDOWS

log = logging.getLogger(__name__)

GITHUB_REPO = "minlebay/speechToText"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
USER_AGENT = f"Voice2Text/{__version__}"
PACKAGE_NAME = "voice2text"
MAX_DOWNLOAD_SIZE = 512 * 1024 * 1024
PROGRESS_INTERVAL = 0.1


class UpdateError(RuntimeError):
    """Ошибка проверки, скачивания или установки обновления."""


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag: str
    name: str
    notes: str
    html_url: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    checksum_name: str = ""
    checksum_url: str = ""


def _version_match(value: str):
    text = str(value or "").strip()
    # Сначала ищем версию из цифр с точками (желательно после v или
    # разделителя), чтобы не принять цифру внутри названия пакета
    # вроде voice2text за номер версии.
    patterns = (
        r"(?:^|[^0-9A-Za-z])v?(\d+(?:\.\d+)+)",
        r"(?:^|[^0-9A-Za-z])v?(\d+)",
        r"(\d+(?:\.\d+)+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match
    return None


def parse_version(value: str) -> tuple[int, ...]:
    """Превращает ``v1.2.3`` (или ``voice2text-v1.2.3``) в ``(1, 2, 3)``."""
    match = _version_match(value)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def normalize_version(tag: str) -> str:
    match = _version_match(tag)
    if match:
        return match.group(1)
    return str(tag or "").strip().lstrip("v")


def is_newer(candidate: str, current: str) -> bool:
    """Сравнивает версии как числовые кортежи, дополняя нулями."""
    candidate_parts = parse_version(candidate)
    current_parts = parse_version(current)
    if not candidate_parts or not current_parts:
        return False
    length = max(len(candidate_parts), len(current_parts))
    left = candidate_parts + (0,) * (length - len(candidate_parts))
    right = current_parts + (0,) * (length - len(current_parts))
    return left > right


def _asset_name(asset: dict) -> str:
    return str(asset.get("name") or "")


def _select_deb_asset(assets: list, version: str) -> Optional[dict]:
    candidates = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = _asset_name(asset).lower()
        if not name.endswith(".deb") or PACKAGE_NAME not in name:
            continue
        if not asset.get("browser_download_url"):
            continue
        candidates.append(asset)
    if not candidates:
        return None

    def score(asset):
        name = _asset_name(asset).lower()
        matches_version = bool(version) and version.lower() in name
        is_amd64 = "amd64" in name
        return (0 if matches_version else 1, 0 if is_amd64 else 1, name)

    return sorted(candidates, key=score)[0]


def _select_windows_asset(assets: list) -> Optional[dict]:
    """Архив Windows-сборки (его собирает scripts/build_windows.py)."""
    for asset in assets:
        if not isinstance(asset, dict) or not asset.get("browser_download_url"):
            continue
        name = _asset_name(asset).lower()
        if name.endswith(".zip") and PACKAGE_NAME in name and "windows" in name:
            return asset
    return None


def _select_checksum_asset(assets: list) -> Optional[dict]:
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = _asset_name(asset).lower()
        if not asset.get("browser_download_url"):
            continue
        if name in ("sha256sums", "sha256sums.txt") or name.endswith(".sha256"):
            return asset
    return None


def check_for_update(
    current_version: str | None = None,
    timeout: float = 15,
) -> Optional[ReleaseInfo]:
    """Возвращает ReleaseInfo, если на GitHub есть более новая версия."""
    if current_version is None:
        current_version = __version__

    request = urllib.request.Request(
        LATEST_RELEASE_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            # В репозитории ещё нет опубликованных релизов.
            return None
        raise UpdateError(f"GitHub вернул ошибку {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise UpdateError(f"не удалось подключиться к GitHub: {reason}") from e

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise UpdateError("GitHub вернул некорректный ответ") from e
    if not isinstance(payload, dict):
        raise UpdateError("GitHub вернул некорректный ответ")

    tag = str(payload.get("tag_name") or "").strip()
    version = normalize_version(tag)
    if not tag or not parse_version(version):
        raise UpdateError("в последнем релизе не указана версия")
    if not is_newer(version, current_version):
        return None

    assets = payload.get("assets") or []
    if not isinstance(assets, list):
        assets = []
    if IS_WINDOWS:
        asset = _select_windows_asset(assets)
        if asset is None:
            # Релиз только для Linux — обновлять Windows-версию нечем.
            return None
    else:
        asset = _select_deb_asset(assets, version)
    checksum_asset = _select_checksum_asset(assets)

    asset_name = _asset_name(asset) if asset else ""
    asset_url = str(asset.get("browser_download_url") or "") if asset else ""
    try:
        asset_size = int(asset.get("size") or 0) if asset else 0
    except (TypeError, ValueError):
        asset_size = 0

    return ReleaseInfo(
        version=version,
        tag=tag,
        name=str(payload.get("name") or tag),
        notes=str(payload.get("body") or ""),
        html_url=str(payload.get("html_url") or ""),
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=max(0, asset_size),
        checksum_name=_asset_name(checksum_asset) if checksum_asset else "",
        checksum_url=(
            str(checksum_asset.get("browser_download_url") or "")
            if checksum_asset
            else ""
        ),
    )


def updates_cache_dir() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "voice2text", "updates")


def _urlopen(request, timeout):
    return urllib.request.urlopen(request, timeout=timeout)


def _validate_deb(path: str, expected_version: str = "") -> None:
    try:
        with open(path, "rb") as f:
            magic = f.read(8)
    except OSError as e:
        raise UpdateError(f"не удалось прочитать скачанный файл: {e}") from e
    if magic != b"!<arch>\n":
        raise UpdateError("скачанный файл повреждён или не является .deb")

    dpkg_deb = shutil.which("dpkg-deb")
    if not dpkg_deb:
        return
    try:
        result = subprocess.run(
            [dpkg_deb, "-f", path, "Package", "Version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log.debug("Не удалось проверить .deb через dpkg-deb: %s", e)
        return
    if result.returncode != 0:
        raise UpdateError("скачанный .deb не читается системой")
    fields = {}
    for line in result.stdout.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
    if fields.get("Package") != PACKAGE_NAME:
        raise UpdateError(
            f"скачанный пакет называется {fields.get('Package')!r}, а не {PACKAGE_NAME!r}"
        )
    if expected_version and fields.get("Version"):
        if parse_version(fields["Version"]) != parse_version(expected_version):
            raise UpdateError(
                f"версия пакета ({fields['Version']}) не совпадает с версией релиза "
                f"({expected_version})"
            )


def _parse_checksum(text: str, filename: str) -> str:
    target = os.path.basename(filename)
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        digest = parts[0].lower()
        name = parts[-1].lstrip("*").split("/")[-1]
        if re.fullmatch(r"[0-9a-f]{64}", digest) and name == target:
            return digest
    return ""


def _verify_checksum(
    path: str,
    release: ReleaseInfo,
    filename: str,
    timeout: float,
) -> None:
    if not release.checksum_url:
        return
    request = urllib.request.Request(
        release.checksum_url,
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with _urlopen(request, timeout=timeout) as response:
            text = response.read(64 * 1024).decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log.warning("Не удалось получить контрольную сумму обновления: %s", e)
        return
    expected = _parse_checksum(text, filename)
    if not expected:
        log.warning("В %s нет контрольной суммы для %s", release.checksum_name, filename)
        return
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(64 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise UpdateError("контрольная сумма скачанного обновления не совпадает")


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def download_update(
    release: ReleaseInfo,
    dest_dir: str | None = None,
    progress: Optional[Callable[[int, int], None]] = None,
    timeout: float = 30,
) -> str:
    """Скачивает .deb релиза и возвращает путь к готовому файлу."""
    if not release.asset_url or not release.asset_name:
        raise UpdateError(f"в релизе {release.version} нет .deb-пакета для установки")

    dest_dir = dest_dir or updates_cache_dir()
    os.makedirs(dest_dir, exist_ok=True)
    filename = os.path.basename(release.asset_name)
    if not filename.endswith(".deb"):
        filename += ".deb"
    final_path = os.path.join(dest_dir, filename)
    part_path = final_path + ".part"

    request = urllib.request.Request(
        release.asset_url,
        headers={"User-Agent": USER_AGENT},
    )
    downloaded = 0
    last_reported = 0.0
    try:
        with _urlopen(request, timeout=timeout) as response, open(part_path, "wb") as out:
            try:
                content_length = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                content_length = 0
            total = content_length or release.asset_size
            if total < 0:
                total = 0
            if progress:
                progress(0, total)
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if downloaded > MAX_DOWNLOAD_SIZE:
                    raise UpdateError("файл обновления слишком большой")
                now = time.monotonic()
                if progress and (
                    now - last_reported >= PROGRESS_INTERVAL
                    or (total and downloaded >= total)
                ):
                    progress(downloaded, total)
                    last_reported = now
            if total and downloaded != total:
                raise UpdateError(
                    f"загрузка прервана: получено {downloaded} из {total} байт"
                )
        _validate_deb(part_path, release.version)
        _verify_checksum(part_path, release, filename, timeout=timeout)
        os.replace(part_path, final_path)
    except UpdateError:
        _remove_quietly(part_path)
        raise
    except urllib.error.HTTPError as e:
        _remove_quietly(part_path)
        raise UpdateError(f"GitHub вернул ошибку {e.code} при скачивании") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        _remove_quietly(part_path)
        reason = getattr(e, "reason", e)
        raise UpdateError(f"не удалось скачать обновление: {reason}") from e

    if progress:
        progress(downloaded, downloaded)
    return final_path


def install_update(deb_path: str, timeout: float = 3600) -> None:
    """Устанавливает .deb через pkexec (пользователь вводит пароль в polkit)."""
    if not os.path.isfile(deb_path):
        raise UpdateError("файл обновления не найден")
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise UpdateError("не найден pkexec (polkit) — установка обновления невозможна")
    apt_get = shutil.which("apt-get")
    dpkg = shutil.which("dpkg")
    if not apt_get and not dpkg:
        raise UpdateError("не найдены apt-get и dpkg — установка обновления невозможна")

    command = [pkexec]
    env_bin = shutil.which("env")
    if env_bin:
        command += [env_bin, "DEBIAN_FRONTEND=noninteractive"]
    if apt_get:
        command += [
            apt_get,
            "install",
            "-y",
            "-o",
            "Dpkg::Options::=--force-confnew",
            os.path.abspath(deb_path),
        ]
    else:
        command += [dpkg, "-i", os.path.abspath(deb_path)]

    log.info("Установка обновления: %s", " ".join(command))
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise UpdateError("установка обновления заняла слишком много времени") from e
    except OSError as e:
        raise UpdateError(f"не удалось запустить pkexec: {e}") from e

    if result.returncode == 0:
        log.info("Обновление установлено")
        return

    output = "\n".join(
        part.strip() for part in (result.stderr, result.stdout) if part and part.strip()
    )
    lowered = output.lower()
    if result.returncode == 126 or "request dismissed" in lowered:
        raise UpdateError("ввод пароля отменён")
    if result.returncode == 127 or "not authorized" in lowered:
        raise UpdateError("нет прав на установку обновления")
    detail = " ".join(output.split())[-300:]
    if detail:
        raise UpdateError(f"установка не удалась (код {result.returncode}): {detail}")
    raise UpdateError(f"установка не удалась (код {result.returncode})")
