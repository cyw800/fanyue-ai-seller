# 凡越AI直播卖货机器人

> 商用 B 端系统：硬件设备 + 代理后台 + 客户客户端 + 直播弹幕问答 + LLM 算力计费

完整安装步骤、配置说明与故障排查见 **《部署文档》**（同交付目录内的 docx）。
本文件只做快速了解与速查。

## 目录结构

```
<项目根>/
├── app/                       # FastAPI 应用包
│   ├── main.py                # 入口：建表、种子数据、路由挂载
│   ├── config.py              # 配置（pydantic-settings，前缀 FANYUE_）
│   ├── db.py                  # SQLite 引擎 + Session + init_db
│   ├── models.py              # SQLAlchemy 数据模型
│   ├── auth.py                # 密码哈希 / Session / 登录装饰器
│   ├── routers/
│   │   ├── admin.py           # 代理/总管理后台（前缀 /cyw800）
│   │   ├── agent.py           # 代理后台（前缀 /agent）
│   │   ├── client.py          # 客户 Web 端（前缀 /client）
│   │   ├── device.py          # 设备 API（前缀 /api/device）
│   │   └── xiaozhi_compat.py  # 小智协议兼容层（前缀 /api/xiaozhi）
│   ├── services/              # 业务服务：LLM、TTS、定价、钱包、弹幕、固件、邮件…
│   │   └── barrage_listener.py# 弹幕 WebSocket 服务（独立进程，8888）
│   ├── templates/             # Jinja2 页面（admin / agent / client）
│   ├── static/                # css / vendor
│   └── firmware/              # 设备烧录固件 bin（不入库，见其 README）
├── client_capture/            # 主播端弹幕采集程序（Python + Node/jsdom 签名）
├── data/                      # 运行时目录：SQLite app.db（自动忽略，不入库）
├── requirements.txt           # 依赖（不锁版本）
├── requirements.lock.txt      # 依赖（锁定版本，Docker 构建用）
├── Dockerfile                 # python:3.11-slim + ffmpeg/libopus + node/jsdom
├── docker-compose.yml         # 单容器双进程部署模板（8000 + 8888）
├── run.py                     # uvicorn 启动器（python run.py）
├── run.bat                    # Windows 一键启动
├── .env.example               # 环境变量模板（复制为 .env 后填值）
└── .gitignore
```

## 快速开始

```bash
cp .env.example .env          # 必填：FANYUE_SECRET_KEY / FANYUE_INTERNAL_TOKEN
                              #       FANYUE_INIT_ADMIN_PASSWORD / FANYUE_PUBLIC_BASE
                              #       MAIL_*（SMTP 发信时才需要）
mkdir -p data                 # SQLite 落盘目录（不存在时启动会报 unable to open database file）
pip install -r requirements.lock.txt

# 方式 A：本机双进程
python run.py                                                     # 8000 主服务
python -m uvicorn app.services.barrage_listener:app \
       --host 0.0.0.0 --port 8888 --log-level info               # 8888 弹幕服务

# 方式 B：Docker（一次拉起两个进程）
docker compose up -d --build
```

入口：

| 入口 | URL | 说明 |
|---|---|---|
| 健康检查 | `http://<host>:8000/health` | 返回 `{"ok":true}` |
| 接口文档 | `http://<host>:8000/docs` | Swagger UI |
| 代理/总后台 | `http://<host>:8000/cyw800/login` | 账号见 `FANYUE_INIT_ADMIN_USERNAME` |
| 客户客户端 | `http://<host>:8000/client/login` | 手机号 + 密码 |
| 设备 API | `POST http://<host>:8000/api/device/activate` | 设备首次激活 |
| 弹幕 WS | `ws://<host>:8888/ws` | 采集端 auth 后推送 |

> 根路径 `/` 只回吐少量公开入口名，不包含后台地址。

## 初始管理员

不再内置默认密码。首次部署时在 `.env` 里设置：

```bash
FANYUE_INIT_ADMIN_USERNAME=admin
FANYUE_INIT_ADMIN_PASSWORD=<自行设置的强密码>
```

未设置密码时不会创建管理员，启动日志会给 WARNING。同时务必设置
`FANYUE_SECRET_KEY`（Session 签名）与 `FANYUE_INTERNAL_TOKEN`（8000↔8888 内部鉴权），
两者为空会导致会话不安全、内部接口一律拒绝（表现为弹幕不播报）。

## 核心数据模型

| 表 | 用途 |
|---|---|
| `admin` | 代理/总管理账号（role: super/agent） |
| `customer` | 客户（phone 唯一、钱包余额） |
| `device` | 设备（device_id 唯一、status: pending/active/bound/frozen） |
| `model_pricing` | 模型定价（每 1k token 价格） |
| `wallet_log` | 钱包流水（加扣款全留痕） |
| `llm_order` | 每次 LLM 调用一条 |
| `recharge_order` | 充值订单 |
| `audit_log` | 审计日志 |

## 业务链路

1. **设备激活**：烧录固件 → 配网 → `POST /api/device/activate`（Headers: Device-Mac / Device-ClientId / Device-Model / Device-Firmware）→ 返回 device_id + 6 位激活码。
2. **客户绑定**：客户注册登录 → 输 device_id + 激活码 → 设备 `pending → bound`。
3. **充值**：客户提交充值 → `recharge_order(pending)` → 支付回调（按实际支付渠道接入）。
4. **推理扣费**：设备 `POST /api/device/chat {model, prompt}` → 算价 → 余额预检 → 调 LLM → 写 `llm_order` + `wallet_log`。
5. **直播弹幕问答**：主播端 `client_capture` 抓弹幕 → 推到 `ws://<host>:8888/ws` → 服务端按 room 找设备 → LLM 生成话术 → TTS → 设备扬声器，同时落库。

## 主要 API

### 设备
- `POST /api/device/activate` — 首次激活
- `POST /api/device/heartbeat` — 心跳（Headers: Device-Id）
- `POST /api/device/chat` — 推理调用（Headers: Device-Id；Body: `{model, prompt}`）

### 代理/总后台（`/cyw800`）
- `GET/POST /cyw800/login`、`GET /cyw800/`（概览）、`/devices`、`/customers`、`/pricing`、`/recharges`、`/usage`、`/llm-providers`、`/stt-providers`、`/tts-providers`、`/announcements`、`/changelog`

### 客户客户端（`/client`）
- `GET/POST /client/login`、`/client/register`、`GET /client/`、`/client/bind-device`、`/client/recharge`、`/client/wallet-log`、`/client/firmware`

## 免责声明

本项目用于自有业务的直播数字人与设备管理。接入抖音等第三方平台时请遵守其平台协议与相关法律法规，
采集端仅采集公开直播间的互动消息，不上传用户隐私数据。