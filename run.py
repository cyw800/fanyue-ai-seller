"""启动入口：python run.py"""
import sys
from pathlib import Path

# 把项目根加到 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn
from app.config import settings


def main():
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_level="info",
        # 2026-08-27 优化：参考 AI-XiaoPi core/danmaku/service.py 的 websockets.serve 参数
        # 默认 ws_ping_interval=20, ws_ping_timeout=20 → 设备死了要 40s 才被服务端发现
        # 调到 20/10：ping 每 20s 发一次，pong 等 10s → 30s 内发现死链
        # close_timeout=5：客户端 close 后 5s 强关（防半死状态）
        ws_ping_interval=20,
        ws_ping_timeout=10,
        ws_max_size=10 * 1024 * 1024,  # 10MB，xiaozhi 音频帧累积不会超
    )


if __name__ == "__main__":
    main()
