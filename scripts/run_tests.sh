#!/usr/bin/env bash
# 运行 migrate_tree 的全部 unittest 测试（仅依赖 Python 标准库）。
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m unittest discover -s tests -t . -v "$@"
