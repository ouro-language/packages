import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from sources import INSPECTOR, WORK

MANIFEST = b"""seal 1
project {
  name = "sample"
  version = "1.2.3"
}
deps {
  my--lib = "^0.1.0" -- sibling
}
"""


class InspectorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=WORK)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_inspector(self, manifest):
        (self.root / "Ouro.seal").write_bytes(manifest)
        return subprocess.run([INSPECTOR, self.root.as_posix()], capture_output=True, timeout=30)

    def test_digest_covers_raw_bytes_and_manifest_in_path_order(self):
        binary = b"\x00\xff\r\n"
        (self.root / "asset.bin").write_bytes(binary)
        result = self.run_inspector(MANIFEST)
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = hashlib.sha256(b"ouro-pkg-tree-v2\n")
        for data in (b"Ouro.seal", MANIFEST, b"asset.bin", binary):
            digest.update(str(len(data)).encode() + b":" + data)
        self.assertEqual(json.loads(result.stdout), {
            "name": "sample", "version": "1.2.3", "dependencies": {"my--lib": "^0.1.0"},
            "digest": "sha256:" + digest.hexdigest(),
        })

    def test_explicit_zero_version_is_valid(self):
        result = self.run_inspector(MANIFEST.replace(b"1.2.3", b"0.0.0"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["version"], "0.0.0")

    def test_malformed_seals(self):
        for manifest, diagnostic in (
            (MANIFEST.replace(b"seal 1", b"seal 2"), b"invalid Ouro.seal at line 1"),
            (MANIFEST.replace(b"version", b"other"), b"invalid package identity"),
            (MANIFEST.replace(b"^0.1.0", b"bad"), b"invalid dependency range for my--lib"),
        ):
            with self.subTest(diagnostic=diagnostic):
                result = self.run_inspector(manifest)
                self.assertEqual(result.returncode, 1)
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
