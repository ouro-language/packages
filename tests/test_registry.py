import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from catalog import (
    decode_json, git as run_git, load_catalog, load_index, publication_changes, read_json, select_set,
    validate_entry, validate_history, version_matches,
)
from registry import validate_lock
from sources import blobs, materialize, pack, source_repo


class RegistryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = "2026-12-21"
        self.pin = self.root / "sets" / f"{self.key}.json"
        self.selection = dict(compiler="d" * 40, packages={"greet": "0.1.0", "hello": "0.1.0"})
        self.pin.parent.mkdir()
        self.pin.write_text(json.dumps(self.selection))
        for name, deps in (("hello", {}), ("greet", {"hello": "^0.1.0"})):
            record = self.root / "index" / name / "0.1.0.json"
            record.parent.mkdir(parents=True)
            data = dict(name=name, version="0.1.0", dependencies=deps, repository="example/library",
                        directory=name, revision="a" * 40, digest="sha256:" + "b" * 64, yanked=False)
            record.write_text(json.dumps(data))
            test = self.root / "tests" / "consumers" / name / "0.1.0.ouro"
            test.parent.mkdir(parents=True)
            test.write_text("test")
        self.record = self.root / "index/hello/0.1.0.json"
        self.hello = read_json(self.record)

    def test_select_latest_and_historical(self):
        new = self.pin.with_name("2026-12-22.json")
        new.write_text(json.dumps(dict(self.selection, compiler="a" * 40)))
        index, sets = load_catalog(self.root)
        self.assertEqual(select_set(index, sets)[0], "2026-12-22")
        self.assertEqual(select_set(index, sets, self.key)[1], self.selection)

    def test_duplicate_keys(self):
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            decode_json(b'{"packages":{"hello":"0.1.0","hello":"0.2.0"}}')

    def test_rejects_invalid_index_fields(self):
        for change in (dict(revision="main"), dict(digest="sha256:" + "A" * 64),
                       dict(version="01.2.3"), dict(yanked=0), dict(name="aux"),
                       dict(name="../lib"), dict(directory="src/../other"),
                       dict(directory="C:\\src"), dict(directory="src//lib"),
                       dict(repository="file:///tmp"), dict(dependencies={"lib": ">= "}),
                       dict(dependencies={"Lib": "*", "lib": "*"}), dict(extra=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_entry(dict(self.hello, **change))

    def test_rejects_empty_set_selector(self):
        with self.assertRaisesRegex(ValueError, "unknown package set"):
            select_set(*load_catalog(self.root), "")

    def test_rejects_package_folders_that_differ_only_in_case(self):
        index = self.root / "index"
        folder = self.root / "aliases"
        folder.mkdir()
        (folder / "Hello").mkdir()
        with patch.object(Path, "iterdir", autospec=True) as list_folders:
            list_folders.side_effect = [(index / "hello", folder / "Hello"), ()]
            with self.assertRaisesRegex(ValueError, "case collision"):
                load_index(index)

    def test_version_must_match_index_path(self):
        self.record.write_text(json.dumps(dict(self.hello, version="0.2.0")))
        with self.assertRaisesRegex(ValueError, "index path mismatch"):
            load_catalog(self.root)

    def test_missing_transitive_package(self):
        self.selection["packages"].pop("hello")
        self.pin.write_text(json.dumps(self.selection))
        with self.assertRaisesRegex(ValueError, "requires missing package hello"):
            load_catalog(self.root)

    def test_missing_historical_test_blocks_latest_set(self):
        new = self.pin.with_name("2026-12-22.json")
        new.write_text(json.dumps(dict(self.selection, packages={"hello": "0.1.0"})))
        test = self.root / "tests/consumers/greet/0.1.0.ouro"
        test.rename(test.with_suffix(".old"))
        with self.assertRaisesRegex(ValueError, "2026-12-21.*missing consumer test"):
            load_catalog(self.root)

    def test_incompatible_dependency_fails_before_build(self):
        new = self.record.with_name("0.2.0.json")
        new.write_text(json.dumps(dict(self.hello, version="0.2.0")))
        self.selection["packages"]["hello"] = "0.2.0"
        self.pin.write_text(json.dumps(self.selection))
        with self.assertRaisesRegex(ValueError, r"greet requires hello \^0.1.0, found 0.2.0"):
            load_catalog(self.root)

    def test_ouro_version_ranges(self):
        for constraint, accepted, rejected in (
            ("1.2.3", "1.2.3", "1.2.4"), ("=1.2.3", "1.2.3", "1.2.2"),
            (">1.2.3", "1.2.4", "1.2.3"), (">=1.2.3", "1.2.3", "1.2.2"),
            ("<1.2.3", "1.2.2", "1.2.3"), ("<=1.2.3", "1.2.3", "1.2.4"),
            ("^0.0.3", "0.0.4", "0.1.0"), ("^0.1.0", "0.1.10", "0.2.0"),
            ("^1.2.3", "1.10.0", "2.0.0"), ("^1.2.3", "1.2.3", "1.2.2"),
            ("~1.2.3", "1.2.4", "1.3.0"), ("~0.0.3", "0.0.4", "0.0.2"),
        ):
            with self.subTest(constraint=constraint):
                self.assertTrue(version_matches(accepted, constraint))
                self.assertFalse(version_matches(rejected, constraint))
        self.assertTrue(version_matches("1.2.3", "*"))

    def test_yanked_selection(self):
        self.record.write_text(json.dumps(dict(self.hello, yanked=True)))
        with self.assertRaisesRegex(ValueError, "yanked"):
            select_set(*load_catalog(self.root), self.key)

    @patch("catalog.publication_changes")
    @patch("catalog.git")
    def test_published_versions_can_only_be_yanked(self, git, changes):
        changes.return_value = [("M", "index/hello/0.1.0.json")]
        git.return_value = self.record.read_bytes()
        sets = {self.key: self.selection}
        self.record.write_text(json.dumps(dict(self.hello, yanked=True)))
        validate_history("a" * 40, self.root, sets)
        self.record.write_text(json.dumps(dict(self.hello, yanked=True, revision="c" * 40)))
        with self.assertRaisesRegex(ValueError, "only yanking"):
            validate_history("a" * 40, self.root, sets)

    @patch("catalog.publication_changes")
    def test_new_records_must_belong_to_latest_set(self, changes):
        latest = "2026-12-22"
        sets = {self.key: self.selection, latest: dict(self.selection, packages={"hello": "0.2.0"})}
        changes.return_value = [("A", f"sets/{latest}.json"), ("A", "index/hello/0.2.0.json")]
        with patch("catalog.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 22, tzinfo=timezone.utc)
            validate_history("a" * 40, self.root, sets)
        for status, path, diagnostic in (
            ("A", "index/hello/0.1.0.json", "unselected entry"),
            ("A", f"sets/{self.key}.json", "only add the latest set"),
            ("M", f"sets/{self.key}.json", "published path"),
            ("D", f"sets/{self.key}.json", "published path"),
        ):
            with self.subTest(path=path, status=status), self.assertRaisesRegex(ValueError, diagnostic):
                changes.return_value = [(status, path)]
                validate_history("a" * 40, self.root, sets)

    @patch("catalog.publication_changes", return_value=[("A", "sets/9999-12-31.json")])
    def test_rejects_future_set(self, _changes):
        with self.assertRaisesRegex(ValueError, "future set date"):
            validate_history("a" * 40, self.root, {"9999-12-31": self.selection})

    @patch("catalog.git")
    def test_untracked_entries_are_checked(self, git):
        git.side_effect = [b"", b"index/hello/0.2.0.json\0"]
        with self.assertRaisesRegex(ValueError, "unselected entry"):
            validate_history("a" * 40, self.root, {self.key: self.selection})

    @patch("catalog.git")
    def test_change_list_preserves_status_and_paths(self, git):
        git.side_effect = [b"M\0index/hello/0.1.0.json\0D\0sets/2026-12-21.json\0",
                           b"sets/2026-12-22.json\0"]
        self.assertEqual(list(publication_changes(self.root, "a" * 40)), [
            ("M", "index/hello/0.1.0.json"),
            ("D", "sets/2026-12-21.json"),
            ("A", "sets/2026-12-22.json"),
        ])

    @patch("sources.git")
    def test_rejects_mismatched_fetched_commit(self, git):
        git.return_value = b"b" * 40 + b"\n"
        with patch("sources.WORK", self.root), self.assertRaisesRegex(ValueError, "revision mismatch"):
            source_repo("example/library", "a" * 40, fetch=True)

    @patch("sources.git")
    def test_incomplete_cache_cannot_use_parent_repository(self, git):
        (self.root / "sources/example/library").mkdir(parents=True)
        git.return_value = b".work/sources/example/library/\n"
        with patch("sources.WORK", self.root), self.assertRaisesRegex(ValueError, "expected a Git repository"):
            source_repo("example/library", "a" * 40, fetch=False)
        self.assertEqual(git.call_count, 1)

    @patch("sources.git")
    def test_partial_checkout_uses_complete_cache(self, git):
        cache = self.root / "sources/ouro-language/ouro"
        cache.mkdir(parents=True)
        git.side_effect = [b"", b"commit\n", b"?missing\n", b"", b"commit\n", b"local\n"]
        with patch("sources.WORK", self.root):
            self.assertEqual(source_repo("ouro-language/ouro", "a" * 40, fetch=False), cache)

    @patch("catalog.subprocess.check_output")
    def test_git_disables_lazy_fetch_and_replacements(self, command):
        run_git(self.root, "rev-parse", "HEAD")
        env = command.call_args.kwargs["env"]
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")

    @patch("sources.git")
    def test_unicode_aliases_are_rejected(self, git):
        paths = "100644 blob a 1\tcaf\u00e9/a\0" "100644 blob b 1\tcafe\u0301/b\0"
        git.side_effect = [paths.encode(), b"x"]
        with self.assertRaisesRegex(ValueError, "collision"):
            list(blobs(self.root, "tree"))

    @patch("sources.git")
    def test_unsafe_git_entries(self, git):
        for row in (b"120000 blob a 1\tlink\0", b"160000 commit b -\tmodule\0",
                    b"100644 blob c 1\t../escape\0", b"100644 blob d 1\tbad\\name\0"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                git.return_value = row
                list(blobs(self.root, "tree"))
        git.side_effect = [b"100644 blob a 1\tSrc/a\0" b"100644 blob b 1\tsrc/b\0", b"x"]
        with self.assertRaisesRegex(ValueError, "collision"):
            list(blobs(self.root, "tree"))

    @patch("sources.git")
    def test_subdirectory_preserves_root_license_markdown(self, git):
        git.side_effect = [b"100644 blob a\tLICENSE.md\0", b"license text"]
        with patch("sources.inspect_package", return_value=(self.hello, self.root)):
            materialize(self.hello, self.root, False)
        self.assertIn("LICENSE.md", git.call_args_list[0].args)
        self.assertEqual((self.root / "notices/hello/LICENSE.md").read_bytes(), b"license text")

    @patch("sources.inspect_package")
    def test_source_disagrees_with_index(self, inspect):
        for field, value in (("dependencies", {"extra": "*"}), ("digest", "sha256:" + "0" * 64)):
            inspect.return_value = (dict(self.hello, **{field: value}), self.root)
            with self.assertRaisesRegex(ValueError, field):
                materialize(self.hello, self.root, False)

    def test_exact_transitive_lock(self):
        entries = select_set(*load_catalog(self.root), self.key)[2]
        locked = [dict(name=name, source=name, version=entry["version"], digest=entry["digest"])
                  for name, entry in entries.items()]
        validate_lock(dict(lockVersion=2, packages=locked[::-1]), "greet", entries)
        for packages in (locked[:1], locked * 2, locked[:1] * 2,
                         [locked[0], dict(locked[1], digest="sha256:" + "0" * 64)]):
            with self.assertRaises(ValueError):
                validate_lock(dict(lockVersion=2, packages=packages), "greet", entries)
        with self.assertRaises(ValueError):
            validate_lock(dict(packages=locked), "greet", entries)
        for version in (1, "2", 2.0):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "lockVersion"):
                validate_lock(dict(lockVersion=version, packages=locked), "greet", entries)

    def test_reproducible_archive(self):
        stage = self.root / "stage"
        binary = stage / "registry/lib/bytes"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"\x00\xff\r\n")
        a, b = self.root / "a.zip", self.root / "b.zip"
        pack(stage, a, self.key, self.selection, {})
        binary.touch()
        pack(stage, b, self.key, self.selection, {})
        self.assertEqual(a.read_bytes(), b.read_bytes())
        with ZipFile(a) as bundle:
            self.assertEqual(bundle.read("registry/lib/bytes"), binary.read_bytes())
