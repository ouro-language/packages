import json
import os
import re
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
COMMIT_SHA = r"[0-9a-f]{40}"
NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
DEPENDENCY_RANGE = rf"\*|([~^=]|>=?|<=?)?({VERSION})"
PACKAGE_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?"
REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        require(key not in fields, f"duplicate key {key!r}")
        fields[key] = value
    return fields


def decode_json(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)


def read_json(path):
    try:
        require(path.is_file() and not path.is_symlink(), "expected a regular file")
        return decode_json(path.read_bytes())
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error


def require_match(value, pattern, field):
    require(isinstance(value, str) and re.fullmatch(pattern, value), f"invalid {field} {value!r}")


def validate_segment(value):
    require_match(value, r'[^<>:"/\\|?*\x00-\x1f]+', "path component")
    require(not value.endswith((".", " ")) and value.lower() != ".git"
            and not PureWindowsPath(value).is_reserved(), f"unsafe path component {value!r}")


def validate_source(repository, revision, directory):
    require_match(repository, REPOSITORY, "repository")
    for part in repository.split("/"):
        validate_segment(part)
    require_match(revision, COMMIT_SHA, "revision")
    require(isinstance(directory, str), "invalid directory")
    if directory:
        for part in directory.split("/"):
            validate_segment(part)


def validate_package_name(name):
    require_match(name, PACKAGE_NAME, "package name")
    validate_segment(name)


def validate_package_map(packages, pattern, field):
    require(isinstance(packages, dict), "expected a package map")
    require(len({name.lower() for name in packages}) == len(packages), "package name case collision")
    for name, value in packages.items():
        validate_package_name(name)
        require_match(value, pattern, f"{field} for {name}")


def validate_entry(entry):
    fields = {"name", "version", "repository", "revision", "directory", "digest", "dependencies", "yanked"}
    require(isinstance(entry, dict) and entry.keys() == fields, "invalid index fields")
    validate_package_name(entry["name"])
    require_match(entry["version"], VERSION, "version")
    validate_source(entry["repository"], entry["revision"], entry["directory"])
    require_match(entry["digest"], r"sha256:[0-9a-f]{64}", "digest")
    require(type(entry["yanked"]) is bool, "expected a boolean yanked flag")
    validate_package_map(entry["dependencies"], DEPENDENCY_RANGE, "dependency range")


def load_index(directory):
    index = {}
    names = set()
    for folder in sorted(directory.iterdir()):
        require(folder.is_dir() and not folder.is_symlink(), f"invalid package directory {folder}")
        require(folder.name.lower() not in names, f"package name case collision at {folder}")
        names.add(folder.name.lower())
        for path in sorted(folder.iterdir()):
            entry = read_json(path)
            try:
                validate_entry(entry)
                require(folder.name == entry["name"] and path.name == entry["version"] + ".json",
                        "index path mismatch")
            except ValueError as error:
                raise ValueError(f"{path}: {error}") from error
            index[entry["name"], entry["version"]] = entry
    return index


def version_matches(version, constraint):
    if constraint == "*":
        return True
    operator, operand = re.fullmatch(DEPENDENCY_RANGE, constraint).groups()
    actual = tuple(map(int, version.split(".")))
    target = tuple(map(int, operand.split(".")))
    # Ouro's sv_caret_limit allows ^0.0.x up to, but excluding, 0.1.0.
    if operator == "^" and target[0]:
        return actual >= target and actual[0] == target[0]
    if operator in ("^", "~"):
        return actual >= target and actual[:2] == target[:2]
    if operator == ">":
        return actual > target
    if operator == ">=":
        return actual >= target
    if operator == "<":
        return actual < target
    if operator == "<=":
        return actual <= target
    return actual == target


def consumer_test(root, name, version):
    path = root / "tests" / "consumers" / name / (version + ".ouro")
    require(path.is_file() and not path.is_symlink(), f"missing consumer test {path}")
    return path


def validate_set(selection, index, root):
    packages = selection["packages"]
    validate_package_map(packages, VERSION, "version")
    require(packages, "empty package set")
    for name, version in packages.items():
        require((name, version) in index, f"missing index entry {name}@{version}")
        for dependency, constraint in index[name, version]["dependencies"].items():
            require(dependency in packages, f"{name} requires missing package {dependency}")
            actual = packages[dependency]
            require(version_matches(actual, constraint),
                    f"{name} requires {dependency} {constraint}, found {actual}")
    if not any(index[item]["yanked"] for item in packages.items()):
        for name, version in packages.items():
            consumer_test(root, name, version)


def load_sets(root=ROOT):
    directory = root / "sets"
    require(directory.is_dir() and not directory.is_symlink(), f"expected directory {directory}")
    sets = {}
    for path in sorted(directory.iterdir()):
        selection = read_json(path)
        try:
            require(path.name == date.fromisoformat(path.stem).isoformat() + ".json", "invalid set date")
            require(isinstance(selection, dict) and selection.keys() == {"compiler", "packages"},
                    "invalid set fields")
            require_match(selection["compiler"], COMMIT_SHA, "compiler")
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
        sets[path.stem] = selection
    require(sets, "no package sets")
    return sets


def load_catalog(root=ROOT):
    directory = root / "index"
    require(directory.is_dir() and not directory.is_symlink(), f"expected directory {directory}")
    index = load_index(directory)
    sets = load_sets(root)
    for set_date, selection in sets.items():
        try:
            validate_set(selection, index, root)
        except ValueError as error:
            raise ValueError(f"sets/{set_date}.json: {error}") from error
    return index, sets


def resolve_date(sets, set_date):
    if set_date is None:
        return max(sets)
    require(set_date in sets, f"unknown package set {set_date!r}")
    return set_date


def select_set(index, sets, set_date=None):
    set_date = resolve_date(sets, set_date)
    selection = sets[set_date]
    entries = {}
    for package, version in sorted(selection["packages"].items()):
        entry = index[package, version]
        require(not entry["yanked"], f"{package}@{version} was yanked")
        entries[package] = entry
    return set_date, selection, entries


def git(repo, *args, input_bytes=None):
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    return subprocess.check_output(["git", "-C", repo, *args], input=input_bytes, timeout=120, env=env)


def publication_changes(root, base):
    paths = ("--", "index", "sets")
    diff = git(root, "diff", "--no-renames", "--name-status", "-z", base, *paths)
    fields = diff.decode().split("\0")
    require(fields[-1] == "" and len(fields) % 2 == 1, "incomplete Git diff")
    for offset in range(0, len(fields) - 1, 2):
        yield fields[offset], fields[offset + 1]
    for path in git(root, "ls-files", "--others", "-z", *paths).decode().split("\0"):
        if path:
            yield "A", path


def validate_history(base, root, sets):
    require_match(base, COMMIT_SHA, "base commit")
    if base == "0" * 40:
        return
    latest = max(sets)
    packages = sets[latest]["packages"]
    for status, path in publication_changes(root, base):
        if status == "A":
            if path.startswith("sets/"):
                require(path == f"sets/{latest}.json", f"only add the latest set: {path}")
                require(latest <= datetime.now(timezone.utc).date().isoformat(), f"future set date: {path}")
            else:
                record = Path(path)
                require(packages.get(record.parent.name) == record.stem, f"unselected entry {path}")
            continue
        require(status == "M" and path.startswith("index/"), f"published path changed: {path}")
        original = decode_json(git(root, "show", f"{base}:{path}"))
        require(not original["yanked"] and read_json(root / path) == dict(original, yanked=True),
                f"only yanking is allowed: {path}")
