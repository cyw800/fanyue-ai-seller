# -*- coding: utf-8 -*-

"""
凡越AI直播卖货机器人 —— 抖音弹幕采集端（主播电脑 / 云端服务器常驻）

作用：
  连接抖音直播间抓取弹幕 / 礼物 / 进场 / 关注 / 点赞 五类实时事件，
  再通过 WebSocket 推送到云端 AI 卖货机器人
  （ws://<你的服务器IP>:8888/ws，也可用环境变量 FANYUE_CAPTURE_WS_URL 指定），
  由云端 barrage_listener（8888）解析落库 + 触发导播：
    ChatMessage  → AI 弹幕问答
    GiftMessage  → 礼物事件（gift）
    MemberMessage→ 进场事件（enter）
    SocialMessage→ 关注事件（follow）
    LikeMessage  → 点赞事件（like）

依赖：
  Python 3.10+；pip install -r requirements.txt
  Node.js（+ jsdom）用于抖音 X-Bogus 签名，路径在 client_config.json 配置

用法：
  python capture.py                 # 读 client_config.json
  python capture.py --live 750526147945     # 命令行覆盖直播间
  python capture.py --token xxx             # 命令行覆盖设备 token
  python capture.py --ws wss://你的域名:8888/ws  # 命令行覆盖云端地址
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
)
log = logging.getLogger("capture")

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

from douyin_live import DouyinLiveClient, SignError  # noqa: E402
from proto_wire import parse_chat_message  # noqa: E402  (保留引用，便于后续扩展)
import websocket  # noqa: E402


# ---------------------------------------------------------------------------
# 云端 WS 客户端（推送到 AI 卖货机器人）
# ---------------------------------------------------------------------------
class CloudPusher:
    """把本地抓到的弹幕通过 WebSocket 推到云端，断线自动重连，先 auth 再发。

    云端协议（见 app/services/barrage_listener.py）：
      1) 连接后首帧发 {"action":"auth","token":"<device.live_barrage_token>"}
      2) 收到 {"ack":true,"room_id":...,"device_id":...}
      3) 之后推事件 {"type":"<ChatMessage|GiftMessage|MemberMessage|SocialMessage|LikeMessage>",
                      "data":{...}}
    """

    def __init__(self, ws_url: str, token: str, room_id: str):
        self.ws_url = ws_url
        self.token = token
        self.room_id = room_id
        self._ws: websocket.WebSocket | None = None
        self._connected = False
        self._reconnect_attempts = 0

    def reconnect(self):
        """（重新）建立连接并完成 auth。供首次连接或断线重连调用。"""
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        log.info("连接云端 %s ...", self.ws_url)
        ws = websocket.create_connection(
            self.ws_url, timeout=15, enable_multithread=True,
        )
        ws.send(json.dumps({"action": "auth", "token": self.token}))
        ack = json.loads(ws.recv())
        if not ack.get("ack"):
            raise ConnectionError(f"云端 auth 拒绝: {ack}")
        log.info("云端 auth 成功 room=%s device=%s", ack.get("room_id"), ack.get("device_id"))
        self._ws = ws
        self._connected = True
        self._reconnect_attempts = 0

    def _ensure_connected(self):
        """确保连接可用；未连接则带退避重连。返回是否可用。"""
        if self._ws is not None and self._connected:
            return True
        self._reconnect_attempts += 1
        delay = min(2 ** min(self._reconnect_attempts, 4), 8)
        log.info("云端未连接，%.1fs 后重连（第 %d 次）", delay, self._reconnect_attempts)
        time.sleep(delay)
        try:
            self.reconnect()
            return True
        except Exception as e:
            log.warning("云端重连失败: %s", e)
            return False

    def push_event(self, msg_type: str, data: dict) -> bool:
        """推送一条任意类型事件到云端（五类消息通用）。

        :param msg_type: ChatMessage / GiftMessage / MemberMessage / SocialMessage / LikeMessage
        :param data:     事件负载（已含 roomId / room_id；调用方负责填入字段）
        """
        if not self._ensure_connected():
            return False
        # 兜底补 roomId
        data.setdefault("roomId", self.room_id)
        data.setdefault("room_id", self.room_id)
        payload = {"type": msg_type, "data": data}
        try:
            self._ws.send(json.dumps(payload, ensure_ascii=False))
            try:
                ack = json.loads(self._ws.recv())
                if not ack.get("ack", True):
                    log.warning("云端 ack=false: %s", ack)
            except Exception:
                pass
            return True
        except Exception as e:
            log.warning("推送失败: %s", e)
            self._connected = False
            return False

    def push(self, content: str, nickname: str, user_id: str = ""):
        """推送一条 ChatMessage 弹幕到云端（push_event 的弹幕别名）。"""
        return self.push_event("ChatMessage", {
            "content": content,
            "nickname": nickname,
            "userId": user_id or "",
        })

    def close(self):
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
        self._ws = None
        self._connected = False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def load_config(path: str | None = None) -> dict:
    p = path or os.path.join(_HERE, "client_config.json")
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(description="抖音弹幕采集 → 推送云端卖货机器人")
    ap.add_argument("--config", default=None, help="client_config.json 路径")
    ap.add_argument("--live", "--live_id", dest="live_id", help="抖音直播间 id（live.douyin.com/后面那串）")
    ap.add_argument("--token", dest="token", help="设备 live_barrage_token")
    ap.add_argument("--ws", dest="ws_url", help="云端 WS 地址（默认读配置）")
    ap.add_argument("--cookie", default="", help="抖音登录 Cookie（可选，有登录态才能收到礼物）")
    ap.add_argument("--room", dest="room_id", help="room_id（默认用直播间 id）")
    ap.add_argument("--proxy", default="", help="抖音出口代理，如 socks5://user:pass@host:port 或 http://user:pass@host:port")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        cfg = {}
        log.warning("未找到 client_config.json，请提供 --live/--token/--ws")

    live_id = args.live_id or cfg.get("live_id") or cfg.get("live")
    token = args.token or cfg.get("token")
    ws_url = (
        args.ws_url
        or cfg.get("ws_url")
        or os.environ.get("FANYUE_CAPTURE_WS_URL")
        or "ws://127.0.0.1:8888/ws"
    )
    room_id = args.room_id or cfg.get("room_id") or live_id
    cookie = args.cookie or cfg.get("cookie", "")
    proxy = args.proxy or cfg.get("proxy", "")

    missing = [n for n, v in (("live_id", live_id), ("token", token)) if not v]
    if missing:
        log.error("缺少必需参数: %s（可用 --live/--token 或配置文件提供）", "/".join(missing))
        sys.exit(1)

    log.info("配置：live_id=%s room=%s 云端=%s", live_id, room_id, ws_url)

    pusher = CloudPusher(ws_url, token, room_id)
    # 启动时先试连一次云端，尽早暴露鉴权问题
    try:
        pusher.reconnect()
    except Exception as e:
        log.error("首次连接云端失败（会继续并自动重连）: %s", e)

    # 抖音客户端回调 —— 五类实时事件全部上报云端
    def _nick(user):
        return (user or {}).get("nick_name", "")

    def _uid(user):
        return str((user or {}).get("id", "")) if user else ""

    def on_chat(user, content):
        nick = _nick(user) or "匿名"
        log.info("[弹幕] %s: %s", nick, content)
        ok = pusher.push_event("ChatMessage", {
            "content": content,
            "nickname": nick,
            "userId": _uid(user),
        })
        if ok:
            log.info("  ↳ 弹幕已推送云端 ✓")

    def on_gift(user, gift_name, combo):
        nick = _nick(user) or "?"
        log.info("[礼物] %s 送出 %s x%s", nick, gift_name, combo)
        ok = pusher.push_event("GiftMessage", {
            "giftName": gift_name or "",
            "giftCount": int(combo or 1),
            "nickname": nick,
            "userId": _uid(user),
        })
        if ok:
            log.info("  ↳ 礼物已推送云端 ✓")

    def on_member(user):
        """进场事件（MemberMessage → enter）"""
        nick = _nick(user)
        if not nick:  # defensive：解析不出昵称则跳过
            return
        log.info("[进场] %s", nick)
        pusher.push_event("MemberMessage", {"nickname": nick, "userId": _uid(user)})

    def on_social(user):
        """关注/分享（SocialMessage → follow，以关注为主）"""
        nick = _nick(user)
        if not nick:
            return
        log.info("[关注] %s", nick)
        pusher.push_event("SocialMessage", {"nickname": nick, "userId": _uid(user)})

    def on_like(user, count):
        """点赞（LikeMessage → like）"""
        nick = _nick(user)
        if not nick:
            return
        log.info("[点赞] %s x%s", nick, count)
        pusher.push_event("LikeMessage", {
            "likeCount": int(count or 1),
            "nickname": nick,
            "userId": _uid(user),
        })

    client = DouyinLiveClient(
        live_id,
        callbacks={
            "on_chat": on_chat,
            "on_gift": on_gift,
            "on_member": on_member,
            "on_social": on_social,
            "on_like": on_like,
        },
        cookie=cookie,
        proxy=proxy,
    )

    log.info("开始连接抖音直播间 %s ...%s", live_id,
             f"（经代理 {proxy.split('@')[-1] if '@' in proxy else proxy}）" if proxy else "")
    try:
        client.connect(block=True)
    except KeyboardInterrupt:
        log.info("收到中断，退出")
    finally:
        client.stop()
        pusher.close()


if __name__ == "__main__":
    main()