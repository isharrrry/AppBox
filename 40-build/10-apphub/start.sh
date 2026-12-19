#!/usr/bin/env sh
# 部署中枢启动入口：等价于手动敲 python -m apphub.host.main
set -eu
cd "$(dirname "$0")"

PY="./.venv/bin/python"
[ -x "$PY" ] || PY="../../.venv/bin/python"
[ -x "$PY" ] || PY="python3"
# src 布局：没有 pip install -e . 时也能直接以源码启动。
PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH

echo
echo "  部署中枢 apphub"
echo "  默认浏览器网页模式；桌面窗口：./start.sh --mode window"
echo "  监听地址与访问令牌见 config/console-settings.json"
echo
exec "$PY" -m apphub.host.main "$@"
