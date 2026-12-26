#!/bin/sh
set -eu
cd "$(dirname "$0")"
# Finder opens a non-interactive shell with a minimal PATH.
export PATH="$PATH:/usr/local/bin:/opt/homebrew/bin:$HOME/.docker/bin"
if ! docker info >/dev/null 2>&1; then
    echo "Docker Desktop must be running. Start Docker and reopen this file." >&2
    exit 1
fi
sh local/site.sh up
open http://127.0.0.1:5173/
