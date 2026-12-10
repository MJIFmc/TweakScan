#!/usr/bin/env bash
# Harmony-scan 后端启动脚本：先检查依赖，缺依赖时给出安装命令（需手动执行，脚本不自动 pip 安装）。
#
# 用法:
#   ./run.sh              # 默认 0.0.0.0:8760
#   PORT=9000 ./run.sh    # 覆盖端口
#   HOST=127.0.0.1 ./run.sh
#
# 中断/停止：前台运行时 Ctrl+C；nohup 后台运行时 `pkill -f 'server/app.py'`。

set -u

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || { echo "[run.sh] 无法进入目录 $SCRIPT_DIR" >&2; exit 1; }

PYTHON="${PYTHON:-python3}"
INSTALL_CMD="$PYTHON -m pip install --break-system-packages -r $SCRIPT_DIR/requirements.txt"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "[run.sh] 未找到 $PYTHON，请先安装 Python 3.10+。" >&2
  exit 1
fi

if ! "$PYTHON" - <<'PY' 2>/dev/null
import sys
try:
    import cv2, flask, numpy, PIL  # noqa: F401
except Exception as exc:  # noqa: BLE001
    print(f"[run.sh] 依赖检查失败: {exc}", file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(0)
PY
then
  echo "[run.sh] 缺少依赖（需要 opencv-python-headless / flask / numpy / pillow）。" >&2
  echo "[run.sh] 请手动执行：" >&2
  echo "         $INSTALL_CMD" >&2
  echo "[run.sh] 安装完成后重新运行 ./run.sh" >&2
  exit 1
fi

# 端口已被占用时给出提示（不自动杀进程，避免误伤队友的服务）
PORT="${PORT:-8760}"
if command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | grep -q ":$PORT "; then
  echo "[run.sh] 警告：端口 $PORT 已有进程在监听，可能启动失败。" >&2
  echo "[run.sh] 如要重启： pkill -f 'server/app.py' 然后重试。" >&2
fi

echo "[run.sh] 启动 Harmony-scan 后端：http://0.0.0.0:$PORT/ （Ctrl+C 停止）"
exec "$PYTHON" server/app.py
