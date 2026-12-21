import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from catalog import (
    ROOT, consumer_test, git, load_catalog, load_sets, read_json, require, resolve_date,
    select_set, validate_history, validate_source,
)
from sources import OURO, WORK, inspect_package, materialize, pack

CHECKS = ("source", "install", "verify", "test")
BUILD_ERRORS = (OSError, ValueError, BadZipFile, subprocess.SubprocessError)


def run_lines(command, cwd):
    result = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, timeout=600)
    if result.returncode:
        sys.stderr.buffer.write(result.stdout)
        result.check_returncode()
    return result.stdout.decode("utf-8").splitlines()


def checkout_revision(pin, probe):
    require((OURO / ".git").exists(), "check out ouro-language/ouro in .work/ouro first")
    revision = git(OURO, "rev-parse", "HEAD").decode().strip()
    require(probe or revision == pin, f"expected Ouro {pin}, found {revision}")
    require(not git(OURO, "status", "--porcelain"), "use a clean Ouro checkout")
    return revision


def build_inspector(revision):
    for option in ("OURO_ROOT", "OURO1_COMPILER", "OURO_BUILD_DIR", "OURO_C_BUILD_DIR",
                   "OURO_PKG_CHECK", "OURO_TEST_CHECK", "OURO_TEST_BUILD",
                   "OURO_HOSTED_COMPILER_WRAPPER", "OURO_BUILD_TOOL_COMPILER",
                   "OURO_PREPARED_COLLECTOR", "OURO_PREPARED_TEST_RUNNER", "OURO_BUILD_TOOL_MODE"):
        require(option not in os.environ, f"unset {option} before building")
    print(f"Building registry tool for Ouro {revision}", file=sys.stderr, flush=True)
    subprocess.run(["sh", "scripts/bootstrap.sh"], cwd=OURO, stdout=sys.stderr, check=True, timeout=5400)
    # The hosted builder requires all source paths to be relative to the Ouro checkout.
    shutil.copyfile(ROOT / "tools/registry.ouro", OURO / "_build/registry.ouro")
    run_lines(["sh", "scripts/build_tool.sh", "_build/registry.ouro", "../registry"], OURO)


def expected_packages(root, entries):
    pending = [root]
    expected = {}
    while pending:
        name = pending.pop()
        if name in expected:
            continue
        entry = entries[name]
        expected[name] = dict(name=name, version=entry["version"], source=name, digest=entry["digest"])
        pending.extend(entry["dependencies"])
    return expected


def validate_lock(lock, root, entries):
    version = lock.get("lockVersion") if isinstance(lock, dict) else None
    require(type(version) is int and version == 2, "expected lockVersion 2")
    packages = lock.get("packages")
    require(isinstance(packages, list), "expected a locked package list")
    missing = expected_packages(root, entries)
    for item in packages:
        require(isinstance(item, dict) and isinstance(item.get("name"), str), "invalid lock entry")
        name = item["name"]
        require(name in missing, f"{root}: unexpected or duplicate lock entry {name}")
        require(missing[name] == item, f"{root}: altered lock entry {name}")
        del missing[name]
    require(not missing, f"{root}: missing locked packages {sorted(missing)}")


def collect_modules(project, source, coil):
    lines = coil("collect", source.relative_to(project).as_posix())
    modules = {(project / line).resolve(strict=True) for line in lines}
    require(source.resolve(strict=True) in modules, f"collector missed {source}")
    return modules


def verify_imports(project, name, coil):
    installed = project / "_ouro_pkgs"
    package = installed / name
    root = installed.resolve(strict=True)
    for source in sorted(package.rglob("*.ouro")):
        for module in sorted(collect_modules(project, source, coil)):
            require(module.is_relative_to(root), f"{source} imports outside installed packages: {module}")


def verify_consumer(workspace, name, entries, row):
    project = workspace / f"consumer-{name}"

    def coil(*args):
        return run_lines(["sh", (OURO / "scripts/coil.sh").as_posix(), *args], project)

    row["install"] = "fail"
    project.mkdir()
    coil("pkg", "init", "--name", "consumer", "--registry", "../unpacked/registry")
    coil("pkg", "add", name, "--range", row["version"])
    coil("pkg", "install", "--sha256")
    validate_lock(read_json(project / "Ouro.lock"), name, entries)
    row["install"] = "pass"

    row["verify"] = "fail"
    require("verify: ok" in coil("pkg", "verify", "--sha256"), "missing verification result")
    verify_imports(project, name, coil)
    row["verify"] = "pass"

    row["test"] = "fail"
    test = project / "consumer.ouro"
    shutil.copyfile(consumer_test(ROOT, name, row["version"]), test)
    package = (project / "_ouro_pkgs" / name).resolve(strict=True)
    modules = collect_modules(project, test, coil)
    require(any(module.is_relative_to(package) for module in modules), f"consumer test does not import {name}")
    lines = coil("test", "consumer.ouro")
    require("test: ok" in lines and "ok run consumer.ouro" in lines, f"consumer test did not run: {lines}")
    row["test"] = "pass"


def write_report(out, result):
    (out / "compatibility.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    table = [f"### Set {result['set']} on Ouro `{result['compiler']}`", ""]
    if "failedPhase" in result:
        table.extend([f"Failed during {result['failedPhase']}.", ""])
    table.extend(["| Package | Version | Source | Install | Verify | Consumer test |",
                  "| --- | --- | --- | --- | --- | --- |"])
    for name, row in result["packages"].items():
        cells = [name, row["version"], *(row[check] for check in CHECKS)]
        table.append("| " + " | ".join(cells) + " |")
    markdown = "\n".join(table)
    print(markdown)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(markdown, file=stream)


def archive_digest(path):
    with path.open("rb") as archive:
        return hashlib.file_digest(archive, "sha256").hexdigest()


def publish_archive(archive, checksum, out):
    require(archive_digest(archive) == checksum, "archive changed during tests")
    checksum_path = out / "registry.zip.sha256"
    stream = checksum_path.open("xb")
    try:
        with stream:
            stream.write(f"{checksum}  registry.zip\n".encode())
        archive.replace(out / "registry.zip")
    except OSError:
        checksum_path.unlink(missing_ok=True)
        raise
    print(f"registry.zip sha256:{checksum}")


def stage_packages(entries, rows, staging, fetch):
    for name, entry in entries.items():
        try:
            materialize(entry, staging, fetch)
            rows[name]["source"] = "pass"
        except BUILD_ERRORS as error:
            rows[name]["source"] = "fail"
            print(f"{name}: {error}", file=sys.stderr)
    require(all(row["source"] == "pass" for row in rows.values()), "package source checks failed")


def verify_packages(archive, workspace, entries, rows):
    with ZipFile(archive) as bundle:
        bundle.extractall(workspace / "unpacked")
    for name, row in rows.items():
        print(f"Testing {name}@{row['version']}", file=sys.stderr, flush=True)
        try:
            verify_consumer(workspace, name, entries, row)
        except BUILD_ERRORS as error:
            print(f"{name}: {error}", file=sys.stderr)
    require(all(row[check] == "pass" for row in rows.values() for check in CHECKS), "incompatible package set")


def build(args, set_date, selection, entries, revision):
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    require(not any(out.iterdir()), f"choose an empty output directory: {out}")
    rows = {name: {"version": entry["version"], **dict.fromkeys(CHECKS, "not run")}
            for name, entry in entries.items()}
    result = dict(set=set_date, compiler=revision, pinnedCompiler=selection["compiler"],
                  mode=args.command, packages=rows)
    # The final rename must stay on the output filesystem, even when --out is on another drive.
    with tempfile.TemporaryDirectory(dir=out) as archive_dir:
        archive = Path(archive_dir) / "candidate"
        phase = "toolchain build"
        try:
            build_inspector(revision)
            phase = "source validation"
            with tempfile.TemporaryDirectory(dir=OURO / "_build") as workspace_dir:
                workspace = Path(workspace_dir)
                staging = workspace / "stage"
                stage_packages(entries, rows, staging, args.fetch)
                phase = "archive creation"
                pack(staging, archive, set_date, selection, entries)
                checksum = archive_digest(archive)
                phase = "package verification"
                verify_packages(archive, workspace, entries, rows)
            if args.command == "build":
                phase = "archive publication"
                publish_archive(archive, checksum, out)
        except BUILD_ERRORS:
            result["failedPhase"] = phase
            raise
        finally:
            write_report(out, result)


def parse_args():
    parser = argparse.ArgumentParser(description="Build compiler-checked Ouro package sets.")
    commands = parser.add_subparsers(dest="command", required=True)
    pin = commands.add_parser("pin", help="validate metadata and print the compiler revision")
    pin.add_argument("--base", metavar="COMMIT", help="check publication changes against a full base SHA")
    entry = commands.add_parser("entry", help="print index JSON for a package at a Git commit")
    entry.add_argument("repository", metavar="OWNER/REPO")
    entry.add_argument("revision", metavar="COMMIT", help="full lowercase Git commit SHA")
    entry.add_argument("--directory", default="", metavar="DIR", help="package directory relative to the Git root")
    build_set = commands.add_parser("build", help="verify the pinned set and write its ZIP, checksum and report")
    probe = commands.add_parser("probe", help="check the set with the current Ouro checkout and write only a report")
    for command in (pin, entry, build_set, probe):
        command.add_argument("--set", dest="set_date", metavar="DATE", help="YYYY-MM-DD (default: latest)")
    for command in (entry, build_set, probe):
        command.add_argument("--fetch", action="store_true", help="allow fetching missing Git commits")
    for command in (build_set, probe):
        command.add_argument("--out", type=Path, default=ROOT / "dist", metavar="DIR",
                             help="new or empty output directory (default: dist)")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.command == "entry":
        validate_source(args.repository, args.revision, args.directory)
        sets = load_sets()
        selection = sets[resolve_date(sets, args.set_date)]
    else:
        index, sets = load_catalog()
        set_date, selection, entries = select_set(index, sets, args.set_date)
        if args.command == "pin":
            if args.base is not None:
                validate_history(args.base, ROOT, sets)
            print(selection["compiler"])
            return

    os.environ.setdefault("OURO_JOBS", "1")
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    revision = checkout_revision(selection["compiler"], args.command == "probe")
    if args.command == "entry":
        build_inspector(revision)
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            entry, _ = inspect_package(args.repository, args.revision, args.directory, Path(tmp) / "pkg", args.fetch)
            print(json.dumps(entry, indent=2))
    else:
        build(args, set_date, selection, entries, revision)


if __name__ == "__main__":
    try:
        main()
    except BUILD_ERRORS as error:
        sys.exit(f"registry: {error}")
