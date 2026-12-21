import json
import shutil
import subprocess
import unicodedata
from zipfile import ZipFile, ZipInfo

from catalog import ROOT, decode_json, git, require, validate_entry, validate_segment, validate_source

WORK = ROOT / ".work"
OURO = WORK / "ouro"
INSPECTOR = WORK / "registry"
UPSTREAM = "ouro-language/ouro"
TREE_LIMIT_BYTES = 512 * 1024**2
NOTICE_FILES = tuple(name + suffix for name in ("LICENSE", "NOTICE", "COPYING") for suffix in ("", ".md", ".txt"))


def has_package(repo, revision, directory):
    # Git otherwise searches the parent directories of an incomplete cache.
    require(not git(repo, "rev-parse", "--show-prefix").strip(), f"expected a Git repository at {repo}")
    kind = git(repo, "cat-file", "--batch-check=%(objecttype)", input_bytes=revision.encode() + b"\n").strip()
    if kind == f"{revision} missing".encode():
        return False
    require(kind == b"commit", f"{revision} is not a commit in {repo}")
    # A partial clone can hold the commit without the package files.
    paths = (directory, *NOTICE_FILES) if directory else ()
    objects = git(repo, "--literal-pathspecs", "rev-list", "--objects", "--no-object-names",
                  "--missing=print", f"{revision}^{{tree}}", "--", *paths)
    return b"?" not in objects


def source_repo(repository, revision, fetch, directory=""):
    if repository.lower() == UPSTREAM and has_package(OURO, revision, directory):
        return OURO
    cache = WORK / "sources" / repository
    if cache.exists() and has_package(cache, revision, directory):
        return cache
    require(fetch, f"missing {repository}@{revision} locally, use --fetch")
    if not cache.exists():
        git(ROOT, "init", "--bare", "--quiet", cache)
    # Keep each fetched commit available offline without relying on FETCH_HEAD.
    ref = f"refs/registry/{revision}"
    git(cache, "-c", "credential.helper=", "-c", "credential.interactive=false", "fetch",
        "--no-tags", "--no-write-fetch-head", "--depth=1", f"https://github.com/{repository}.git",
        f"{revision}:{ref}")
    fetched = git(cache, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    require(fetched == revision, f"revision mismatch for {repository}: expected {revision}, found {fetched}")
    return cache


def blobs(repo, tree):
    paths = {}
    total_bytes = 0
    for row in git(repo, "ls-tree", "-rlz", tree).split(b"\0"):
        if not row:
            continue
        header, raw_path = row.split(b"\t", 1)
        mode, kind, object_id, size = header.split()
        name = raw_path.decode("utf-8")
        require(kind == b"blob" and mode in (b"100644", b"100755"), f"unsupported Git entry {name!r}")
        parts = name.split("/")
        for depth, part in enumerate(parts, start=1):
            validate_segment(part)
            prefix = "/".join(parts[:depth])
            key = unicodedata.normalize("NFC", prefix.casefold())
            previous = paths.setdefault(key, prefix)
            require(previous == prefix, f"path collision between {previous!r} and {prefix!r}")
        total_bytes += int(size)
        require(total_bytes < TREE_LIMIT_BYTES, f"package {tree} reaches the 512 MiB limit")
        yield name, git(repo, "cat-file", "blob", object_id.decode())


def inspect_package(repository, revision, directory, dest, fetch):
    validate_source(repository, revision, directory)
    repo = source_repo(repository, revision, fetch, directory)
    tree = f"{revision}:{directory}" if directory else revision
    dest.mkdir(parents=True)
    has_source = False
    for name, body in blobs(repo, tree):
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(body)
        if path.suffix == ".ouro":
            has_source = True
    require(has_source, f"no Ouro sources in {tree}")
    result = subprocess.check_output([INSPECTOR, dest.as_posix()], timeout=120)
    entry = dict(decode_json(result), repository=repository, revision=revision, directory=directory, yanked=False)
    validate_entry(entry)
    return entry, repo


def copy_notices(repo, revision, destination):
    for record in git(repo, "ls-tree", "-z", revision, "--", *NOTICE_FILES).split(b"\0"):
        if record.startswith((b"100644 blob ", b"100755 blob ")):
            header, name = record.split(b"\t", 1)
            object_id = header.split()[2].decode()
            destination.mkdir(parents=True, exist_ok=True)
            (destination / name.decode()).write_bytes(git(repo, "cat-file", "blob", object_id))


def materialize(entry, staging, fetch):
    name = entry["name"]
    dest = staging / "registry" / name
    actual, repo = inspect_package(entry["repository"], entry["revision"], entry["directory"], dest, fetch)
    for field, expected in entry.items():
        require(actual[field] == expected, f"{field} mismatch, found {actual[field]!r}")
    if entry["directory"]:
        copy_notices(repo, entry["revision"], staging / "notices" / name)


def pack(staging, archive, set_date, selection, entries):
    metadata = dict(selection, date=set_date, index=entries)
    (staging / "set.json").write_bytes((json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode())
    with ZipFile(archive, "x") as output:
        for path in sorted(staging.rglob("*"), key=lambda p: p.relative_to(staging).as_posix()):
            if path.is_file():
                info = ZipInfo(path.relative_to(staging).as_posix())
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                with path.open("rb") as source, output.open(info, "w") as member:
                    shutil.copyfileobj(source, member)
