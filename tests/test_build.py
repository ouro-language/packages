import io
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import registry
from catalog import read_json


class CommandTests(unittest.TestCase):
    def test_invalid_arguments_fail_before_compiler_checkout(self):
        for command, diagnostic in (
            (["pin", "--base="], "base commit"),
            (["pin", "--set="], "unknown package set"),
            (["entry", "example/library", "main"], "revision"),
            (["entry", "example/library", "b" * 40, "--directory", "../lib"], "path component"),
        ):
            with self.subTest(command=command), patch.object(sys, "argv", ["registry.py", *command]):
                with patch("registry.checkout_revision") as checkout, self.assertRaisesRegex(ValueError, diagnostic):
                    registry.main()
                checkout.assert_not_called()


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "_build").mkdir()
        self.enterContext(patch("registry.OURO", self.root))
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=""))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.build_inspector = self.enterContext(patch("registry.build_inspector"))
        self.out = self.root / "dist"
        self.pin = "a" * 40
        self.selection = {"compiler": self.pin, "packages": {"lib": "1.0.0"}}
        self.entries = {"lib": {"version": "1.0.0"}}

    def run_build(self, mode="build"):
        args = Namespace(command=mode, fetch=False, out=self.out)
        revision = self.pin if mode == "build" else "b" * 40
        registry.build(args, "2026-12-21", self.selection, self.entries, revision)

    def test_entry_uses_compiler_before_replacement_is_indexed(self):
        sets = {"2026-12-22": self.selection}
        self.enterContext(patch("registry.load_sets", return_value=sets))
        self.enterContext(patch("registry.load_catalog", side_effect=AssertionError("unexpected catalog read")))
        self.enterContext(patch("registry.WORK", self.root))
        self.enterContext(patch.object(sys, "argv", ["registry.py", "entry", "example/lib", "b" * 40]))
        with patch("registry.checkout_revision", return_value=self.pin) as checkout:
            with patch("registry.inspect_package", return_value=(self.entries, self.root)):
                registry.main()
        checkout.assert_called_once_with(self.pin, False)

    def test_failed_probe_records_compiler_and_skipped_checks(self):
        self.build_inspector.side_effect = OSError("compiler failed")
        with self.assertRaisesRegex(OSError, "compiler failed"):
            self.run_build("probe")
        report = read_json(self.out / "compatibility.json")
        self.assertEqual(report["failedPhase"], "toolchain build")
        self.assertEqual(report["pinnedCompiler"], self.pin)
        self.assertEqual(report["compiler"], "b" * 40)
        self.assertEqual(report["packages"]["lib"]["source"], "not run")
        self.assertEqual(list(self.out.iterdir()), [self.out / "compatibility.json"])

    @patch("registry.materialize", side_effect=ValueError("digest mismatch"))
    def test_source_error_stops_before_packing(self, _materialize):
        with patch("registry.pack") as pack, self.assertRaisesRegex(ValueError, "source checks failed"):
            self.run_build()
        pack.assert_not_called()
        report = read_json(self.out / "compatibility.json")
        self.assertEqual(report["packages"]["lib"]["source"], "fail")
        self.assertEqual(report["packages"]["lib"]["install"], "not run")
        self.assertIn("lib: digest mismatch", self.errors.getvalue())
        self.assertFalse((self.out / "registry.zip").exists())

    def test_install_failure_includes_project_creation(self):
        (self.root / "consumer-lib").mkdir()
        row = {"install": "not run"}
        with self.assertRaises(FileExistsError):
            registry.verify_consumer(self.root, "lib", self.entries, row)
        self.assertEqual(row["install"], "fail")

    def test_import_must_use_installed_copy(self):
        project = self.root / "app"
        for path in ("app/_ouro_pkgs/lib/src/lib.ouro", "app/_ouro_pkgs/hello/src/lib.ouro",
                     "unpacked/registry/hello/src/lib.ouro", "std/io.ouro"):
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()

        def collect(command, source):
            self.assertEqual(command, "collect")
            return [dependency, source]

        dependency = "_ouro_pkgs/hello/src/lib.ouro"
        registry.verify_imports(project, "lib", collect)
        for dependency in ("../unpacked/registry/hello/src/lib.ouro", "../std/io.ouro"):
            with self.subTest(path=dependency), self.assertRaisesRegex(ValueError, "outside installed"):
                registry.verify_imports(project, "lib", collect)

    def test_consumer_must_import_package_under_test(self):
        project = self.root / "consumer-lib"
        test = self.root / "tests/consumers/lib/1.0.0.ouro"
        test.parent.mkdir(parents=True)
        test.touch()
        self.enterContext(patch("registry.ROOT", self.root))
        self.enterContext(patch("registry.read_json", return_value={}))
        self.enterContext(patch("registry.validate_lock"))

        def run(command, cwd):
            if "install" in command:
                for name in ("lib", "hello"):
                    package = project / "_ouro_pkgs" / name
                    package.mkdir(parents=True)
                    (package / "lib.ouro").touch()
            if "collect" in command:
                return ["_ouro_pkgs/hello/lib.ouro", command[-1]]
            if "test" in command:
                self.fail("unrelated test was run")
            return ["verify: ok"]

        row = dict(version="1.0.0")
        with patch("registry.run_lines", side_effect=run), self.assertRaisesRegex(ValueError, "does not import lib"):
            registry.verify_consumer(self.root, "lib", self.entries, row)
        self.assertEqual(row["verify"], "pass")
        self.assertEqual(row["test"], "fail")

    def test_failed_publication_is_reported(self):
        def stage(entry, directory, fetch):
            directory.mkdir()

        def verify(project, name, entries, row):
            row.update(install="pass", verify="pass", test="pass")

        self.enterContext(patch("registry.materialize", side_effect=stage))
        self.enterContext(patch("registry.verify_consumer", side_effect=verify))
        with patch.object(Path, "replace", side_effect=OSError("rename failed")):
            with self.assertRaisesRegex(OSError, "rename failed"):
                self.run_build()
        report = read_json(self.out / "compatibility.json")
        self.assertEqual(report["failedPhase"], "archive publication")
        self.assertEqual(list(self.out.iterdir()), [self.out / "compatibility.json"])

    def test_rejects_archive_changed_by_consumer(self):
        archive = self.root / "candidate"
        archive.write_bytes(b"before")
        digest = registry.archive_digest(archive)
        archive.write_bytes(b"after")
        self.out.mkdir()
        with self.assertRaisesRegex(ValueError, "archive changed"):
            registry.publish_archive(archive, digest, self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_failed_rename_leaves_no_checksum(self):
        self.out.mkdir()
        archive = self.root / "candidate"
        archive.write_bytes(b"archive")
        with patch.object(Path, "replace", side_effect=OSError("rename failed")):
            with self.assertRaisesRegex(OSError, "rename failed"):
                registry.publish_archive(archive, registry.archive_digest(archive), self.out)
        self.assertEqual(list(self.out.iterdir()), [])
