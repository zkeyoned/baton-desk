#!/bin/bash
# Open the desktop window. Uses a local electron if there is one (npm i), else whatever `electron` is on PATH,
# else the one named in ELECTRON.
cd "$(dirname "$0")"
E=${ELECTRON:-$( [ -x node_modules/.bin/electron ] && echo node_modules/.bin/electron || command -v electron )}
[ -x "$E" ] || { echo "electron not found: run 'npm i' in desktop/ first, or set ELECTRON=/path/to/electron"; exit 1; }
exec "$E" . "$@"
