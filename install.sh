#!/bin/sh
# Installs OfflineNalanda on a Mac.
#
#   curl -LsSf https://raw.githubusercontent.com/jammastergirish/offlinenalanda/main/install.sh | sh
#
# It installs uv (the tool OfflineNalanda's Python code runs with) if you don't have it,
# downloads OfflineNalanda, copies it into ~/OfflineNalanda/app, adds the `offlinenalanda`
# command, and opens the setup screen in your browser. Nothing big downloads until you
# choose what you want on that screen.
set -eu

REPO="${OFFLINENALANDA_REPO:-jammastergirish/offlinenalanda}"
BRANCH="${OFFLINENALANDA_BRANCH:-main}"

if [ "$(uname)" != "Darwin" ]; then
  echo "OfflineNalanda runs on macOS only." >&2
  exit 1
fi

UV="$(command -v uv 2>/dev/null || true)"
if [ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ]; then UV="$HOME/.local/bin/uv"; fi
if [ -z "$UV" ]; then
  echo "Installing uv, the tool OfflineNalanda runs with (https://docs.astral.sh/uv/)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  UV="$HOME/.local/bin/uv"
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
echo "Downloading OfflineNalanda…"
curl -LsSf "https://github.com/$REPO/archive/refs/heads/$BRANCH.tar.gz" | tar -xz -C "$TMP" --strip-components 1

"$UV" run --quiet --script "$TMP/offlinenalanda.py" setup
