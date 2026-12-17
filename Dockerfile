FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# 换 apt 源到清华镜像（deb.debian.org 国际源太慢，build 时常卡 5+ 分钟）
RUN sed -i 's|http://deb.debian.org|https://mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null \
    || sed -i 's|http://deb.debian.org|https://mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list 2>/dev/null

# AI 音频流水线依赖：libopus 给 opuslib 用，ffmpeg 给 mp3→pcm 用
# 2026-08-27 弹幕云端采集：装 Node.js + jsdom（抖音 X-Bogus 签名必须在 Web 环境算）
RUN apt-get update && apt-get install -y --no-install-recommends \
        libopus0 ffmpeg nodejs npm \
        && rm -rf /var/lib/apt/lists/*

# 全局装 jsdom（生产环境用 cd /app && node sign.js）
# 锁定 26.x：最新 30.x undici 调 webidl.util.markAsUncloneable 新接口会爆；抖音签名的 bytedance/webidl 是 0.0.x 老接口
RUN npm install -g jsdom@26.1.0 --registry=https://registry.npmmirror.com \
    && rm -rf /root/.npm/_cacache

COPY requirements.lock.txt .
RUN pip install --no-cache-dir -r requirements.lock.txt \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    --timeout 120 --retries 5

COPY . .

# 暴露两个端口：
#   8000 = FastAPI 主服务（admin/client/device API）
#   8888 = 弹幕 WebSocket 接收服务（barrage_listener）
EXPOSE 8000 8888

# 内部进程间共享密钥（8888 barrage → 8000 主进程调 /internal/xiaozhi/speak）
# 生产部署时通过 docker run -e FANYUE_INTERNAL_TOKEN=<random> 注入；这里给个空值作为兜底
ENV FANYUE_INTERNAL_TOKEN=""
# 8000 主进程在容器内监听 127.0.0.1:8000，8888 同容器访问
ENV FANYUE_MAIN_API_BASE="http://127.0.0.1:8000"

# 用 bash -c 同时拉起两个进程（容器内需要 uvicorn 两个实例）
CMD ["bash", "-c", "python run.py & python -m uvicorn app.services.barrage_listener:app --host 0.0.0.0 --port 8888 --log-level info"]
