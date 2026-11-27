#!/usr/bin/env sh
# PC Monitor (Linux/macOS). Moc CPU z RAPL wymaga root:  sudo ./start.sh --remote
cd "$(dirname "$0")" && exec python3 pcmon.py "$@"
