#!/usr/bin/env bash
# 银河麒麟 / Linux：前台直接运行；--bg、--status、--stop、--desktop、--app 见 --help。
set -eu
cd -- "$(dirname -- "$0")"
if ! command -v python3 >/dev/null 2>&1 ||
   ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' >/dev/null 2>&1; then
  echo '工作台需要 Python 3.8 或更高版本。' >&2
  exit 1
fi
export PYTHONUTF8=1
exec python3 -u gw_runtime.py "$@"
