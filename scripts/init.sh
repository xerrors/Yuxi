#!/bin/bash
# 两个平台使用同一份配置逻辑。
set -e
for python in python3 python; do
    if command -v "$python" >/dev/null && "$python" -I -S -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        script=${BASH_SOURCE[0]}
        [[ "$script" == */* ]] || script="./$script"
        exec "$python" -I -S -B -X utf8 "${script%/*}/init.py" "$@"
    fi
done
echo 'Initialization requires Python 3.9+ on the host.' >&2
exit 1
