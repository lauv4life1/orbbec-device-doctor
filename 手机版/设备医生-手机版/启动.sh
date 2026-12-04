#!/data/data/com.termux/files/usr/bin/sh
# 设备医生·手机版 启动（Termux）
cd "$(dirname "$0")" || exit 1
exec python server.py --open
