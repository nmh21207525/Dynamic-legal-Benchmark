#!/bin/sh
# POSIX launcher, Python standard library only.
set -eu
umask 077
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
for python in python3 python3.14 python3.13 python3.12 python3.11; do
    if command -v "$python" >/dev/null 2>&1 && "$python" -I -S -B -c 'import sys;sys.exit(sys.version_info < (3,11))'; then
        exec "$python" -I -S -B "$here/bench.py" "$@"
    fi
done
echo '需要 Python 3.11 或更高版本。' >&2
exit 2
