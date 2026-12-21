# Ouro packages

This registry distributes checked sets of Ouro libraries for `coil pkg`.
Each set pins a compiler commit and one version of every selected package.
The [2026-12-21 set](sets/2026-12-21.json) pairs [Ouro 503181e][compiler]
with two upstream samples. [greet](index/greet/0.1.0.json) depends on
[hello](index/hello/0.1.0.json).

## Try greet

From the root of a [built Ouro checkout][build-ouro] at `503181e`, run
this command in a POSIX shell. Both packages are already in the checkout.

```sh
sh scripts/coil.sh eval samples/pkg/app/src/main.ouro \
  --eval 'greet_of String "Hello!"' --type String --fuel 16000
```

The result is `"Hello!"`. Try changing the string. The sample imports
`greet` directly from the bundled registry.

To install both packages, run these commands from the same checkout root.
If `_build/greet-demo/` already exists, use a fresh directory name.

```sh
mkdir _build/greet-demo &&
  cp -R samples/pkg/app samples/pkg/registry _build/greet-demo/ &&
  cd _build/greet-demo/app &&
  sh ../../../scripts/coil.sh pkg install --sha256 &&
  sh ../../../scripts/coil.sh pkg verify --sha256
```

Coil installs `greet` and `hello` at `0.1.0` and prints `verify: ok`.
The generated `Ouro.lock` and `_ouro_pkgs/` stay under `_build/`.

## Use a checked set in your project

To pin the 2026-12-21 archive, select a successful push to `main`
from the [CI runs][runs]. Set `RUN` to its run ID and `SHA256` to the
64 hex digits after `registry.zip sha256:` in its build log. Save both
values in your project.

Start in a fresh directory with a POSIX shell, Git, Python 3 and `sha256sum`.
Set `OURO` to the absolute path of the [built compiler checkout][build-ouro].
The download uses an authenticated GitHub CLI. Keep the archive because
Actions artifacts expire. For offline use, copy your saved `registry.zip`
into the directory and skip the `gh run download` line.

```sh
set -eu
gh run download "$RUN" -R ouro-language/packages -n registry
printf '%s  registry.zip\n' "$SHA256" | sha256sum -c -
python3 -m zipfile -e registry.zip snapshot
expected=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["compiler"])' < snapshot/set.json)
actual=$(git -C "$OURO" rev-parse HEAD)
if [ "$actual" != "$expected" ]; then
  printf 'Expected Ouro %s, found %s\n' "$expected" "$actual" >&2
  exit 1
fi
mkdir app
cd app
sh "$OURO/scripts/coil.sh" pkg init --name app --registry ../snapshot/registry
sh "$OURO/scripts/coil.sh" pkg add greet --range '^0.1.0'
sh "$OURO/scripts/coil.sh" pkg install --sha256
sh "$OURO/scripts/coil.sh" pkg verify --sha256
```

Verification prints `verify: ok`. In `app/`, `Ouro.seal` lists `greet` and
`Ouro.lock` records both `greet` and `hello`. Commit both files. Before
reinstalling an existing project, verify against its trusted lock. Coil
replaces the installed packages and the lock during installation. See the
[Coil package reference][coil-pkg].

The archive stores package files in `registry/`, their source revisions
and digests in `set.json`, and the sample packages' upstream notices in `notices/`.

## Build from source

Start at the repository root with Git, a POSIX shell, Python 3.12,
a GCC-compatible C compiler and `sha256sum`. The first build clones Ouro into `.work/ouro`
and needs a new or empty `dist/`. Consumer tests execute package code.
When checking an untrusted submission, review the changes and run the
build in a disposable environment without credentials.

```sh
set -eu
python3 -B -m unittest discover -s tests -v
pin=$(python3 -B tools/registry.py pin)
git clone --no-checkout https://github.com/ouro-language/ouro.git .work/ouro
git -C .work/ouro checkout --detach "$pin"
python3 -B tools/registry.py build --fetch
python3 -B tests/check_inspector.py -v
(cd dist && sha256sum -c registry.zip.sha256)
```

A successful build writes `registry.zip`, `registry.zip.sha256` and
`compatibility.json` to `dist/`. The [Ouro inspector](tools/registry.ouro)
checks manifests, version ranges and v2 tree digests. The builder packs
the committed files in a fixed order with fixed timestamps, unpacks the
archive and installs each package separately. It checks the transitive
lock against the index and verifies the installed sources. Each package
must resolve its imports within the installed packages. The consumer test
must import the package it tests, directly or through another module.

For an offline rebuild, keep a clean compiler checkout and all package
files in local Git objects. A partial clone may lack those files. Use
`--fetch` to cache missing commits in `.work/sources/OWNER/REPO`.
Once the commits are available locally, run
`python3 -B tools/registry.py build --out dist/offline`.
Each build needs a new or empty output directory. Run one build at a time
per checkout because the tools share `.work/`. Set `OURO_JOBS` to change
the local default of one worker.

For an older set, pass the same `--set YYYY-MM-DD` to `pin` and `build`.
Check out the commit printed by `pin` before building.

## Submit a package

Keep the same package name and capitalization across versions. Use three
numeric version components without leading zeros, such as `1.2.3`. A
dependency range accepts `*`, an exact version or a version prefixed by
`=`, `>`, `>=`, `<`, `<=`, `~` or `^`. Write the range without spaces.

1. Commit the sources, `Ouro.seal` and applicable license and notices to a
   public GitHub repository. Every file in the package directory contributes
   to its digest. Exclude build output, symlinks and submodules.
2. From the registry root with the pinned compiler in `.work/ouro`, run
   `python3 -B tools/registry.py entry OWNER/REPO FULL_COMMIT --fetch`.
   Use the package repository and its full lowercase commit SHA. For a
   subdirectory, add `--directory path/to/package`. After the command
   succeeds, save its JSON output to `index/NAME/VERSION.json`. The archive
   includes root files named `LICENSE`, `NOTICE` or `COPYING` with no extension
   or with `.md` or `.txt`. Put other required notices inside the package.
3. Add a runnable test at `tests/consumers/NAME/VERSION.ouro`. The runner
   places it beside the installed `_ouro_pkgs/`. Import `../../../std/test.ouro`
   for assertions, as in the [greet consumer test](tests/consumers/greet/0.1.0.ouro).
4. Add a later `sets/YYYY-MM-DD.json` dated no later than today in UTC.
   Include the compiler commit and every dependency. Run
   `python3 -B tools/registry.py pin --base FULL_BASE_SHA` with the full
   base commit SHA. Build with the selected compiler and open a pull request.

The history check compares `index/` and `sets/` with the base commit and
includes untracked files. On pushes to `main`, CI uses the last successful
registry publication as the base. Every new entry must appear in the latest
set. `pin` checks dependency ranges and requires consumer tests for every
version in each set that can still be built.

Published sets are immutable. To withdraw a version, set `yanked` to `true`
in its index entry. All other fields must stay unchanged. A build rejects
any set that selects a yanked version. Add a replacement set if the current
one selects it. You can still run `entry` to prepare a replacement. It uses
the selected compiler even while the package list is incomplete.

## Compatibility reports

The [CI workflow](.github/workflows/registry.yml) checks pull requests
and pushes to `main` with the Linux C-hosted toolchain. A successful push
uploads the `registry` artifact. Windows native and browser WASM builds
require separate tests.

The `compatibility` artifact records source, install, verification and
consumer test results for each package. Skipped checks show `not run`.
If the build fails, `failedPhase` in the report identifies the failed
step, including final ZIP publication. Use the archive and checksum only
after the build exits successfully.

The Monday run, scheduled for 04:17 UTC, checks the latest set against
upstream `main` and uploads the report. To repeat a run, use the registry
commit from that run and check out the report's `compiler` commit in
`.work/ouro`. Run the following command at the registry root with
`YYYY-MM-DD` replaced by the report's `set` value and a fresh output directory.

```sh
python3 -B tools/registry.py probe --set YYYY-MM-DD --fetch --out dist/probe
```

## License

The registry is available under the [Mother of Licenses 1.0](LICENSE)
(`LicenseRef-MoL-1.0`). Third-party packages retain their own licenses.

[build-ouro]: https://github.com/ouro-language/ouro/blob/503181e00aaf86a87a0fc03a659d724577cb6ffc/docs/getting_started.md
[coil-pkg]: https://github.com/ouro-language/ouro/blob/503181e00aaf86a87a0fc03a659d724577cb6ffc/docs/pkg.md
[compiler]: https://github.com/ouro-language/ouro/commit/503181e00aaf86a87a0fc03a659d724577cb6ffc
[runs]: https://github.com/ouro-language/packages/actions/workflows/registry.yml
