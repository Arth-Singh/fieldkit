#!/usr/bin/env bash
# Build the release packages of fieldkit: the sdist, a wheel for this machine, and
# manylinux2014 wheels (glibc 2.17 or later) for x86_64 and aarch64, cross-compiled with zig.
#
# Usage: scripts/build-wheels.sh OUT_DIR
#
# Needs git, rustup (the Linux targets are added with `rustup target add`), uv, and network
# access for the build tools. maturin and zig are installed into a temporary venv. The
# wheels use the stable ABI of Python 3.11, so one wheel serves every later Python.
#
# The packages are built from the committed tree (`git archive HEAD`), not from the working
# copy, in a build folder of a neutral name. Rust records the source paths of the crates in
# the binary, and maturin records the path of each local crate in the SBOM of a wheel, so
# the home folder and the build folder are mapped to neutral names. The script fails if a
# package still holds the home folder, the temporary folder or the name of the user.
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 OUT_DIR" >&2
  exit 2
fi
out=$(mkdir -p "$1" && cd "$1" && pwd)
root=$(cd "$(dirname "$0")/.." && pwd)
linux_targets=(x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu)

command -v git >/dev/null || { echo "git is needed: the packages are built from the committed tree" >&2; exit 1; }
command -v rustup >/dev/null || { echo "rustup is needed: the Linux targets come from it" >&2; exit 1; }
command -v uv >/dev/null || { echo "uv is needed" >&2; exit 1; }
if [ -n "$(git -C "$root" status --porcelain --untracked-files=no)" ]; then
  echo "the working copy has changes that are not committed; the packages are built from HEAD" >&2
  echo "commit them or set them aside first" >&2
  exit 1
fi
# The cargo of rustup knows the added targets; another cargo on PATH, such as the one of a
# system package, does not.
PATH="$(dirname "$(command -v rustup)"):$PATH"
rustup target add "${linux_targets[@]}"

build=/tmp/fieldkit-build.$$
tools=$(mktemp -d)
trap 'rm -rf "$tools" "$build"' EXIT
mkdir "$build"
git -C "$root" archive HEAD | tar -x -C "$build"

# Of several prefixes that match a path, rustc applies the last one given.
cargo_home=${CARGO_HOME:-$HOME/.cargo}
export RUSTFLAGS="${RUSTFLAGS:-} --remap-path-prefix=$HOME=/home --remap-path-prefix=$cargo_home=/cargo --remap-path-prefix=$build=/build"

uv venv -q "$tools/venv"
uv pip install -q --python "$tools/venv/bin/python" "maturin>=1.16,<2.0" ziglang
# maturin finds zig through the Python of the venv (`python -m ziglang`).
PATH="$tools/venv/bin:$PATH"
maturin="$tools/venv/bin/maturin"

cd "$build"
"$maturin" sdist --out "$out"
"$maturin" build --release --out "$out"
for target in "${linux_targets[@]}"; do
  "$maturin" build --release --zig --target "$target" --compatibility manylinux2014 --out "$out"
done

# Fail if a package names a folder of this machine or the user.
private=("$HOME" "/$(id -un)/" "$(cd "$tools" && pwd -P)")
if [ -n "${TMPDIR:-}" ]; then
  private+=("$(cd "$TMPDIR" && pwd -P)" "${TMPDIR%/}")
fi
check="$tools/check"
status=0
for package in "$out"/fieldkit-*; do
  rm -rf "$check" && mkdir "$check"
  case "$package" in
    *.whl) unzip -q "$package" -d "$check" ;;
    *.tar.gz) tar -xzf "$package" -C "$check" ;;
    *) continue ;;
  esac
  for text in "${private[@]}"; do
    if grep -r -a -l -F -- "$text" "$check" >/dev/null; then
      echo "$(basename "$package") holds a path of this machine: $text" >&2
      status=1
    fi
  done
done
[ "$status" -eq 0 ] || exit 1
ls -l "$out"
