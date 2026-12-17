# 凡越AI卖货机器人 · 抖音弹幕采集端

主播在自己电脑上运行本工具，把抖音直播间的弹幕实时推到云端 AI 卖货机器人，
由云端自动回答客户问题（走设备 LLM 算力）。

## 架构

```
主播电脑（本目录）
  douyin_live.py —— 直连抖音直播间 WebSocket 抓弹幕/礼物
        │  on_chat 回调
capture.py —— 把弹幕转成 ChatMessage
        │  WebSocket（auth + 推送）
        ▼
云端 ws://<你的服务器IP>:8888/ws（app/services/barrage_listener.py）
        │  按 room_id 找设备 → 调 LLM
        ▼
AI 回答落库 + TTS → 设备扬声器
```

## 需要什么（主播机）

1. **Python 3.10+**
2. **Node.js**（含 jsdom，抖音 X-Bogus 签名用）
3. 网络能访问抖音直播 + `<你的服务器IP>:8888`

## 首次配置（一次性）

编辑 **`client_config.json`**，只需确认前 3 项：

| 字段 | 说明 | 示例 |
|---|---|---|
| `ws_url` | 云端 WS 地址 | `wss://<你的域名>:8888/ws` |
| `token` | **设备 live_barrage_token**（后台「直播」里生成/查看） | `<登录后台后在「直播」页生成>` |
| `node` | node.exe 完整路径 | `C:\Program Files\nodejs\node.exe` |
| `node_path` | node_modules 目录（含 jsdom） | `C:\Program Files\nodejs\node_modules` |
| `cookie` | （可选）抖音登录 Cookie，有登录态才能收到礼物 | 留空用匿名 |

> `live_id` / `room_id` 不用填——**每次开播直播间地址都会变**，启动时现输。

## 启动（每次开播）

- **双击 `start.bat`** → 提示「请输入本次直播间地址或ID」→ 粘贴本次直播链接
  （如 `https://live.douyin.com/750526147945`）或纯数字 ID → 回车即启动。
  程序会自动提取直播间 ID 并覆盖 live_id / room_id。
- 或命令行：`python capture.py --live <本次直播间ID>`（需同时 `--room` 保持一致）

看到日志 `[弹幕] 昵称: 内容 ↳ 已推送云端 ✓` 即采集成功。

## 文件说明

- `capture.py` —— 主程序（抓弹幕 + 推云端）
- `extract_live.py` —— 从输入的地址/ID 中提取直播间 ID（供 start.bat 调用）
- `douyin_live.py` / `proto_wire.py` —— 抖音 WebSocket 客户协议（WebSocket + protobuf wire 解析）
- `sign.js` / `sign_driver.js` —— 抖音 X-Bogus 签名（Node+jsdom）
- `douyin.proto` —— 协议字段参考
- `client_config.json` —— 采集端配置
- `requirements.txt` / `start.bat` —— 依赖与一键启动

## 免责声明

本工具仅用于学习交流，接入抖音直播请注意平台条款，遵守相关法律法规。