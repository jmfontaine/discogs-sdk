#!/usr/bin/env bash
# A mutation can break request handling. Keep even the worker processes offline.
set -euo pipefail

case $(uname -s) in
    Darwin) isolate=(sandbox-exec -p '(version 1)(allow default)(deny network*)') ;;
    Linux) isolate=(unshare --user --map-current-user --net) ;;
    *) echo 'Mutation testing requires network isolation on macOS or Linux.' >&2; exit 1 ;;
esac

home=$(mktemp -d)
trap 'rm -rf -- "$home"' EXIT
env -i PATH="$PATH" HOME="$home" TMPDIR="$home" UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 \
    "${isolate[@]}" mutmut run --max-children 2 -- "$@"
