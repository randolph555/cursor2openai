#!/bin/bash

echo "停止所有相关进程..."
pkill -9 -f cursor_proxy.py 2>/dev/null
pkill -9 -f Chromium 2>/dev/null
sleep 2

echo "启动服务..."
cd "$(dirname "$0")"

# 从 .env 文件读取 API_KEY（如果存在）
if [ -f .env ]; then
    export $(cat .env | grep -v '^#' | xargs)
fi

# 如果没有设置 API_KEY，使用默认值
if [ -z "$API_KEY" ]; then
    export API_KEY="s1"
    echo "⚠️  使用默认 API_KEY，建议创建 .env 文件设置自定义密钥"
fi

nohup python3 cursor_proxy.py > /tmp/cursor_proxy.log 2>&1 &
PID=$!

sleep 3

if ps -p $PID > /dev/null; then
    echo "✅ 服务已启动 (PID: $PID)"
    echo "📝 日志文件: /tmp/cursor_proxy.log"
    echo "🌐 服务地址: http://localhost:8888"
    echo "🔑 API Key: $API_KEY"
    echo
    echo "测试命令:"
    echo "  curl http://localhost:8888/health"
    echo
    echo "停止服务:"
    echo "  pkill -f cursor_proxy.py"
else
    echo "❌ 服务启动失败，查看日志: tail -f /tmp/cursor_proxy.log"
    exit 1
fi
