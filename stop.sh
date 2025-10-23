#!/bin/bash

echo "停止 Cursor Proxy 服务..."

pkill -9 -f cursor_proxy.py 2>/dev/null
pkill -9 -f Chromium 2>/dev/null

sleep 1

if pgrep -f cursor_proxy.py > /dev/null; then
    echo "❌ 停止失败，仍有进程在运行"
    ps aux | grep cursor_proxy.py | grep -v grep
    exit 1
else
    echo "✅ 服务已停止"
fi
