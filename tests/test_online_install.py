import hashlib
import io
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
TEST_TAG = "v7.8.9"
PACKAGE = f"traffic-balancer-{TEST_TAG}"
ARCHIVE = f"{PACKAGE}.tar.gz"
REPO = "https://github.com/ShuShengSeven/traffic-balancer"
SCRIPT_URL = "https://raw.githubusercontent.com/ShuShengSeven/traffic-balancer/main/install-online.sh"


class OnlineInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.scratch = self.directory / "tmp"
        self.scratch.mkdir()
        self.env = {
            **os.environ,
            "PATH": f"{self.directory}:{os.environ['PATH']}",
            "TMPDIR": str(self.scratch),
            "TB_TEST_DIR": temporary.name,
            "TB_TEST_SCRIPT": str(PROJECT / "install-online.sh"),
            "TB_TEST_REPO": REPO,
            "TB_TEST_TAG": TEST_TAG,
            "TB_TEST_ARCHIVE": ARCHIVE,
            "TB_TEST_SCRIPT_URL": SCRIPT_URL,
            "TB_TEST_CASE": "success",
        }
        self.write_executable("sudo", '#!/bin/bash\nexec "$@"\n')
        self.write_executable("curl", """#!/usr/bin/env python3
import os
import shutil
import sys
from pathlib import Path

directory = Path(os.environ["TB_TEST_DIR"])
mode = os.environ["TB_TEST_CASE"]
repo = os.environ["TB_TEST_REPO"]
tag = os.environ["TB_TEST_TAG"]
archive = os.environ["TB_TEST_ARCHIVE"]
url = sys.argv[-1]
with (directory / "requests").open("a") as requests:
    print(url, file=requests)
if url == os.environ["TB_TEST_SCRIPT_URL"]:
    if mode == "empty":
        sys.exit(22)
    script = Path(os.environ["TB_TEST_SCRIPT"]).read_text()
    if mode == "interrupted":
        # Simulate losing the last bytes of the actual installer.
        print(script.rstrip()[:-1], end="")
        sys.exit(18)
    print(script, end="")
elif url == f"{repo}/releases/latest":
    print(f"{repo}/releases/tag/{tag}", end="")
else:
    filename = url.rsplit("/", 1)[-1]
    if url != f"{repo}/releases/download/{tag}/{filename}" or filename not in (archive, "SHA256SUMS"):
        sys.exit(1)
    if mode == "missing" and filename == "SHA256SUMS":
        sys.exit(22)
    shutil.copyfile(directory / filename, sys.argv[sys.argv.index("--output") + 1])
""")
        payload = b'touch "$TB_TEST_DIR/installed"\n'
        with tarfile.open(self.directory / ARCHIVE, "w:gz") as archive:
            entry = tarfile.TarInfo(f"{PACKAGE}/install.sh")
            entry.size = len(payload)
            archive.addfile(entry, io.BytesIO(payload))
        digest = hashlib.sha256((self.directory / ARCHIVE).read_bytes()).hexdigest()
        (self.directory / "SHA256SUMS").write_text(f"{digest}  {ARCHIVE}\n")

    def write_executable(self, filename, content):
        path = self.directory / filename
        path.write_text(content)
        path.chmod(0o755)

    def install(self, mode="success"):
        readme = (PROJECT / "README.md").read_text(encoding="utf-8")
        match = re.search(r"^### 一键安装\n.*?^~~~bash\n(.*?)^~~~$", readme, re.M | re.S)
        self.assertIsNotNone(match)
        command = match[1].strip()
        self.assertEqual(len(command.splitlines()), 1)
        result = subprocess.run(
            ["bash", "-o", "pipefail", "-c", command],
            cwd=self.directory, env={**self.env, "TB_TEST_CASE": mode},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(list(self.scratch.iterdir()), [])
        return result

    def test_install_uses_one_release_tag(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.directory / "installed").is_file())
        self.assertEqual((self.directory / "requests").read_text().splitlines(), [
            SCRIPT_URL,
            f"{REPO}/releases/latest",
            f"{REPO}/releases/download/{TEST_TAG}/{ARCHIVE}",
            f"{REPO}/releases/download/{TEST_TAG}/SHA256SUMS",
        ])

    def test_interrupted_script_does_not_execute_downloaded_prefix(self):
        self.assertNotEqual(self.install("interrupted").returncode, 0)
        self.assertFalse((self.directory / "installed").exists())
        self.assertEqual((self.directory / "requests").read_text().splitlines(), [SCRIPT_URL])

    def test_failed_script_download_with_no_body_does_not_install(self):
        self.assertEqual(self.install("empty").returncode, 22)
        self.assertFalse((self.directory / "installed").exists())
        self.assertEqual((self.directory / "requests").read_text().splitlines(), [SCRIPT_URL])

    def test_missing_checksum_stops_install(self):
        self.assertNotEqual(self.install("missing").returncode, 0)
        self.assertFalse((self.directory / "installed").exists())

    def test_wrong_checksum_stops_install(self):
        (self.directory / "SHA256SUMS").write_text(f"{'0' * 64}  {ARCHIVE}\n")
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 校验失败", result.stderr)
        self.assertFalse((self.directory / "installed").exists())


if __name__ == "__main__":
    unittest.main()
