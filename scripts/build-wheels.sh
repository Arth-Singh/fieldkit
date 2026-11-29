#!/usr/bin/env bash
# Build the release packages of fieldkit: the sdist, a wheel for this machine, and
# manylinux2014 wheels (glibc 2.17 or later) for x86_64 and aarch64, cross-compiled with zig.
#
# Usage: scripts/build-wheels.sh OUT_DIR
#
# Needs rustup (the Linux targets are added with `rustup target add`), uv, and network
# access for the build tools. maturin and zig are installed into a temporary venv. The
# wheels use the stable ABI of Python 3.11, so one wheel serves every later Python.
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 OUT_DIR" >&2
  exit 2
fi
out=$(mkdir -p "$1" && cd "$1" && pwd)
root=$(cd "$(dirname "$0")/.." && pwd)
linux_targets=(x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu)

command -v rustup >/dev/null || { echo "rustup is needed: the Linux targets come from it" >&2; exit 1; }
command -v uv >/dev/null || { echo "uv is needed" >&2; exit 1; }
# The cargo of rustup knows the added targets; another cargo on PATH, such as the one of a
# system package, does not.
PATH="$(dirname "$(command -v rustup)"):$PATH"
rustup target add "${linux_targets[@]}"

tools=$(mktemp -d)
trap 'rm -rf "$tools"' EXIT
uv venv -q "$tools/venv"
uv pip install -q --python "$tools/venv/bin/python" "maturin>=1.16,<2.0" ziglang
# maturin finds zig through the Python of the venv (`python -m ziglang`).
PATH="$tools/venv/bin:$PATH"
maturin="$tools/venv/bin/maturin"

cd "$root"
"$maturin" sdist --out "$out"
"$maturin" build --release --out "$out"
for target in "${linux_targets[@]}"; do
  "$maturin" build --release --zig --target "$target" --compatibility manylinux2014 --out "$out"
done
ls -l "$out"
