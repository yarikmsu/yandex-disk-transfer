#!/usr/bin/env bash
# Installs what ydisk needs and prepares the .env file for the Yandex token.
set -euo pipefail

BASE="$(cd "$(dirname "$0")" && pwd)"

if [[ "$(uname)" != "Darwin" ]]; then
  echo "ydisk needs macOS: it imports into Photos.app." >&2
  exit 1
fi
if ! command -v brew >/dev/null; then
  echo "Install Homebrew first: https://brew.sh" >&2
  exit 1
fi

command -v uv >/dev/null || brew install uv
(cd "$BASE" && uv sync --quiet)

if [[ ! -f "$BASE/.env" ]]; then
  cp "$BASE/env.example" "$BASE/.env"
  chmod 600 "$BASE/.env"
fi
if grep -q '^YANDEX_TOKEN=paste_here' "$BASE/.env"; then
  echo "Next: get a token at https://yandex.ru/dev/disk/poligon/ and paste it into $BASE/.env"
  exit 0
fi

# ydisk reads .env and writes out/ in the folder it runs in
cd "$BASE"
./ydisk check
