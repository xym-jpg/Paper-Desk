#!/bin/sh
set -eu
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
command -v python3 >/dev/null || { echo '目标服务器需要 Python 3.9 或以上版本。' >&2; exit 1; }
exec python3 -I -B "$(dirname -- "$0")/install.py" "$@"
