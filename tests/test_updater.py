import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

from voice2text import updater
from voice2text.updater import (
    ReleaseInfo,
    UpdateError,
    check_for_update,
    download_update,
    install_update,
    is_newer,
    normalize_version,
    parse_version,
)


class FakeResponse:
    def __init__(self, data, headers=None):
        self._bio = io.BytesIO(data)
        self.headers = headers or {}

    def read(self, size=-1):
        return self._bio.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_release(version="1.0.29", **kwargs):
    values = dict(
        version=version,
        tag=f"v{version}",
        name=f"Voice2Text {version}",
        notes="",
        html_url=f"https://github.com/minlebay/speechToText/releases/tag/v{version}",
        asset_name=f"voice2text_{version}_amd64.deb",
        asset_url=f"https://example.test/voice2text_{version}_amd64.deb",
        asset_size=0,
    )
    values.update(kwargs)
    return ReleaseInfo(**values)


class VersionTests(unittest.TestCase):
    def test_parse_and_normalize(self):
        self.assertEqual(parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("voice2text-v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("no-version"), ())
        self.assertEqual(normalize_version("v1.0.28"), "1.0.28")
        self.assertEqual(normalize_version("voice2text-v2.1.0"), "2.1.0")

    def test_is_newer(self):
        self.assertTrue(is_newer("1.0.28", "1.0.27"))
        self.assertTrue(is_newer("1.1.0", "1.0.99"))
        self.assertTrue(is_newer("2.0", "1.9.9"))
        self.assertFalse(is_newer("1.0.27", "1.0.27"))
        self.assertFalse(is_newer("1.0.9", "1.0.10"))
        self.assertFalse(is_newer("1.0", "1.0.0"))
        self.assertFalse(is_newer("bad", "1.0.0"))


class CheckUpdateTests(unittest.TestCase):
    def _payload(self, tag="v1.0.29", assets=None):
        return {
            "tag_name": tag,
            "name": "Voice2Text 1.0.29",
            "body": "Изменения",
            "html_url": "https://github.com/minlebay/speechToText/releases/tag/v1.0.29",
            "assets": assets
            if assets is not None
            else [
                {
                    "name": "SHA256SUMS",
                    "browser_download_url": "https://example.test/SHA256SUMS",
                    "size": 96,
                },
                {
                    "name": "voice2text_1.0.29_amd64.deb",
                    "browser_download_url": "https://example.test/voice2text_1.0.29_amd64.deb",
                    "size": 1234,
                },
                {
                    "name": "voice2text_1.0.29_arm64.deb",
                    "browser_download_url": "https://example.test/voice2text_1.0.29_arm64.deb",
                    "size": 1234,
                },
            ],
        }

    @patch("voice2text.updater.IS_WINDOWS", False)
    @patch("voice2text.updater.urllib.request.urlopen")
    def test_returns_available_release(self, urlopen):
        urlopen.return_value = FakeResponse(
            json.dumps(self._payload()).encode("utf-8")
        )
        release = check_for_update("1.0.28")
        self.assertIsNotNone(release)
        self.assertEqual(release.version, "1.0.29")
        self.assertEqual(release.tag, "v1.0.29")
        self.assertEqual(release.asset_name, "voice2text_1.0.29_amd64.deb")
        self.assertEqual(release.asset_size, 1234)
        self.assertEqual(release.checksum_url, "https://example.test/SHA256SUMS")

    @patch("voice2text.updater.urllib.request.urlopen")
    def test_no_update_when_latest_is_current_or_older(self, urlopen):
        urlopen.return_value = FakeResponse(
            json.dumps(self._payload(tag="v1.0.28")).encode("utf-8")
        )
        self.assertIsNone(check_for_update("1.0.28"))

    @patch("voice2text.updater.urllib.request.urlopen")
    def test_no_releases_returns_none(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            updater.LATEST_RELEASE_URL, 404, "Not Found", {}, None
        )
        self.assertIsNone(check_for_update("1.0.28"))

    @patch("voice2text.updater.urllib.request.urlopen")
    def test_network_error_raises_update_error(self, urlopen):
        urlopen.side_effect = urllib.error.URLError("no network")
        with self.assertRaises(UpdateError):
            check_for_update("1.0.28")


class DownloadUpdateTests(unittest.TestCase):
    def test_download_writes_file_and_reports_progress(self):
        data = b"!<arch>\nfake deb content"
        release = make_release(asset_size=len(data))
        progress = []
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "voice2text.updater.urllib.request.urlopen",
                return_value=FakeResponse(data),
            ), patch("voice2text.updater._validate_deb"):
                path = download_update(
                    release,
                    dest_dir=tmp,
                    progress=lambda done, total: progress.append((done, total)),
                )
            self.assertTrue(os.path.isfile(path))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), data)
            self.assertFalse(os.path.exists(path + ".part"))
            self.assertEqual(progress[0], (0, len(data)))
            self.assertEqual(progress[-1], (len(data), len(data)))

    def test_checksum_mismatch_raises_and_removes_partial_file(self):
        data = b"!<arch>\nfake deb content"
        checksum = "0" * 64 + "  voice2text_1.0.29_amd64.deb\n"
        release = make_release(
            asset_size=len(data),
            checksum_name="SHA256SUMS",
            checksum_url="https://example.test/SHA256SUMS",
        )
        with tempfile.TemporaryDirectory() as tmp:
            responses = [
                FakeResponse(data),
                FakeResponse(checksum.encode("utf-8")),
            ]
            with patch(
                "voice2text.updater.urllib.request.urlopen", side_effect=responses
            ), patch("voice2text.updater._validate_deb"):
                with self.assertRaisesRegex(UpdateError, "контрольная сумма"):
                    download_update(release, dest_dir=tmp)
            self.assertEqual(os.listdir(tmp), [])

    def test_valid_checksum_passes(self):
        data = b"!<arch>\nfake deb content"
        digest = hashlib.sha256(data).hexdigest()
        checksum = f"{digest}  voice2text_1.0.29_amd64.deb\n"
        release = make_release(
            asset_size=len(data),
            checksum_name="SHA256SUMS",
            checksum_url="https://example.test/SHA256SUMS",
        )
        with tempfile.TemporaryDirectory() as tmp:
            responses = [
                FakeResponse(data),
                FakeResponse(checksum.encode("utf-8")),
            ]
            with patch(
                "voice2text.updater.urllib.request.urlopen", side_effect=responses
            ), patch("voice2text.updater._validate_deb"):
                path = download_update(release, dest_dir=tmp)
            self.assertTrue(os.path.isfile(path))

    def test_invalid_deb_header_rejected(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"not a deb")
            path = tmp.name
        try:
            with self.assertRaisesRegex(UpdateError, "не является .deb"):
                updater._validate_deb(path)
        finally:
            os.unlink(path)

    def test_missing_asset_raises(self):
        release = make_release(asset_name="", asset_url="")
        with self.assertRaisesRegex(UpdateError, "нет .deb"):
            download_update(release)


class InstallUpdateTests(unittest.TestCase):
    def test_install_uses_pkexec_and_apt_get(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"!<arch>\n")
            path = tmp.name
        try:
            which = {
                "pkexec": "/usr/bin/pkexec",
                "apt-get": "/usr/bin/apt-get",
                "dpkg": "/usr/bin/dpkg",
                "env": "/usr/bin/env",
            }
            with patch(
                "voice2text.updater.shutil.which", side_effect=lambda name: which.get(name)
            ), patch(
                "voice2text.updater.subprocess.run",
                return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
            ) as run:
                install_update(path)
            command = run.call_args.args[0]
            self.assertEqual(command[0], "/usr/bin/pkexec")
            self.assertIn("/usr/bin/apt-get", command)
            self.assertIn("install", command)
            self.assertIn("-y", command)
            self.assertIn(os.path.abspath(path), command)
        finally:
            os.unlink(path)

    def test_cancelled_password_is_reported(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"!<arch>\n")
            path = tmp.name
        try:
            which = {
                "pkexec": "/usr/bin/pkexec",
                "apt-get": "/usr/bin/apt-get",
                "dpkg": "/usr/bin/dpkg",
                "env": "/usr/bin/env",
            }
            with patch(
                "voice2text.updater.shutil.which", side_effect=lambda name: which.get(name)
            ), patch(
                "voice2text.updater.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=126,
                    stdout="",
                    stderr="Error executing command as another user: Request dismissed",
                ),
            ):
                with self.assertRaisesRegex(UpdateError, "ввод пароля отменён"):
                    install_update(path)
        finally:
            os.unlink(path)

    def test_missing_pkexec_raises(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"!<arch>\n")
            path = tmp.name
        try:
            with patch("voice2text.updater.shutil.which", return_value=None):
                with self.assertRaisesRegex(UpdateError, "pkexec"):
                    install_update(path)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
