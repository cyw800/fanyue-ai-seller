# -*- coding: utf-8 -*-
"""
抖音直播弹幕 WebSocket 直连客户端

流程（参考 douyinLiveWebFetcher 协议）：
1. 访问 https://live.douyin.com/ 拿 ttwid cookie
2. 访问直播间页 https://live.douyin.com/{live_id} 提取真实 room_id
3. 拼接 wss 地址 -> 取参数子集做 md5 -> 调 sign.js(Node+jsdom) 生成 X-Bogus 签名
4. 建立 WebSocket，收到 PushFrame 后 gzip 解压 -> Response -> 分发消息
5. 服务器要求 need_ack 时回 ack 帧；断线自动重连（指数退避）

依赖：requests / websocket-client / node(带 jsdom)
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import random
import re
import string
import subprocess
import threading
import time
import uuid

import requests
import websocket

# 兼容两种用法：作为包(绘画项目里 python -m danmaku.douyin_live)或独立脚本(client_capture)
try:
    from . import proto_wire as pw
except ImportError:
    import proto_wire as pw

log = logging.getLogger("douyin_live")

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_BASE_URL = "https://live.douyin.com"
# 2026-09-26 修复（任务511 路线A）：抖音 IM 长连接必须发心跳，否则服务端约 21s 后
# 主动断链（实测每轮只活 21s，且只能收到房间快照、收不到任何 WebcastChatMessage）。
# 原值 heartbeatDuration=0 表示"不要心跳" -> 必然被踢。
_HEARTBEAT_DURATION_MS = 10000       # 请求心跳间隔（毫秒）：10s
_HEARTBEAT_MIN_INTERVAL_S = 5.0      # 实际发送的最小间隔（秒），防抖

_WSS_HOST = "wss://webcast5-ws-web-hl.douyin.com/webcast/im/push/v2/"

# 参与 md5 签名的参数（顺序不能乱）
_SIGN_PARAMS = [
    "live_id", "aid", "version_code", "webcast_sdk_version",
    "room_id", "sub_room_id", "sub_channel_id", "did_rule",
    "user_unique_id", "device_platform", "device_type", "ac",
    "identity",
]

_SIGN_JS_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_local_config() -> dict:
    """从本目录 client_config.json 读取 node 路径（便于移植到不同主播机）。
    结构: {"node": ".../node.exe", "node_path": ".../node_modules", ...}
    """
    cfg_path = os.path.join(_SIGN_JS_DIR, "client_config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict):
            return cfg
    except FileNotFoundError:
        pass
    except Exception:
        log.warning("client_config.json 读取失败，使用环境变量/默认值")
    return {}


_CFG_CACHE = None


def _cfg() -> dict:
    global _CFG_CACHE
    if _CFG_CACHE is None:
        _CFG_CACHE = _load_local_config()
    return _CFG_CACHE


def _resolve_node() -> str:
    """解析 node 可执行文件：本地配置 > 环境变量 > 探测(which node) > 常见便携路径"""
    c = _cfg()
    if c.get("node"):
        return c["node"]
    env = os.environ.get("DANMU_PAINTER_NODE") or os.environ.get("CLIENT_CAPTURE_NODE")
    if env and os.path.exists(env):
        return env
    import shutil
    found = shutil.which("node")
    if found:
        return found
    # 便携 node：本目录 portable_node.exe 之类
    for cand in ("portable_node.exe", os.path.join(_SIGN_JS_DIR, "node", "node.exe")):
        p = os.path.join(_SIGN_JS_DIR, cand) if not os.path.isabs(cand) else cand
        if os.path.exists(p):
            return p
    raise SignError("找不到 node 可执行文件，请在 client_config.json 配置 node 路径")


def _resolve_node_path() -> str:
    """jsdom 所在 node_modules 目录：config > 环境变量 > node 同目录就近探测"""
    c = _cfg()
    if c.get("node_path"):
        return c["node_path"]
    env = os.environ.get("DANMU_PAINTER_NODE_PATH") or os.environ.get("CLIENT_CAPTURE_NODE_PATH")
    if env and os.path.isdir(env):
        return env
    # 与本项目一致的托管 node 布局
    for base in (os.path.dirname(os.path.abspath(_resolve_node())),):
        cand = os.path.join(base, "node_modules")
        if os.path.isdir(cand):
            return cand
    # 便携包：同目录 node_modules / vendor_node_modules
    for cand in (os.path.join(_SIGN_JS_DIR, "node_modules"),
                 os.path.join(_SIGN_JS_DIR, "vendor_node_modules")):
        if os.path.isdir(cand):
            return cand
    return ""


_NODE = _resolve_node()
_NODE_PATH = _resolve_node_path()


def _rand_digits(n: int) -> str:
    return "".join(random.choice(string.digits) for _ in range(n))


def generate_ms_token(length: int = 107) -> str:
    base = string.ascii_letters + string.digits + "=_"
    return "".join(random.choice(base) for _ in range(length))


class SignError(RuntimeError):
    pass


def sign_wss_url(wss: str, node: str | None = None, node_path: str | None = None) -> str:
    """
    对 wss 地址生成 X-Bogus 签名并拼接 signature 参数。
    签名算法：取关键参数拼接 -> md5 -> Node 调用 sign.js 的 getSign。
    """
    from urllib.parse import urlparse

    params = _SIGN_PARAMS
    wss_maps = dict()
    for kv in urlparse(wss).query.split("&"):
        if "=" in kv:
            k, v = kv.split("=", 1)
            wss_maps[k] = v
    tpl = ",".join(f"{p}={wss_maps.get(p, '')}" for p in params)
    md5_param = hashlib.md5(tpl.encode("utf-8")).hexdigest()

    node = node or _NODE
    node_path = node_path or _NODE_PATH
    driver = os.path.join(_SIGN_JS_DIR, "sign_driver.js")
    env = dict(os.environ)
    if node_path:
        env["NODE_PATH"] = node_path
    try:
        proc = subprocess.run(
            [node, driver, md5_param],
            capture_output=True,
            timeout=60,
            env=env,
            cwd=_SIGN_JS_DIR,
        )
    except FileNotFoundError:
        raise SignError(f"找不到 node 可执行文件: {node}")
    except subprocess.TimeoutExpired:
        raise SignError("签名脚本执行超时（60s）")
    if proc.returncode != 0:
        raise SignError(f"签名脚本失败: {proc.stderr.decode('utf-8', 'ignore')[:500]}")
    try:
        ret = json.loads(proc.stdout.decode("utf-8", "ignore").strip())
        bogus = ret.get("X-Bogus")
    except Exception:
        raise SignError(f"签名输出无法解析: {proc.stdout[:200]!r}")
    if not bogus:
        raise SignError("签名结果缺少 X-Bogus")
    sep = "&" if "?" in wss else "?"
    return wss + f"{sep}signature={bogus}"


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------

class DouyinLiveClient:
    """抖音直播间弹幕/礼物抓取客户端（线程内运行，可被 FastAPI 等宿主调用）。"""

    def __init__(self, live_id: str, callbacks: dict | None = None, cookie: str = "",
                 proxy: str = ""):
        """
        :param live_id: 直播间 URL 中的 id（如 live.douyin.com/261378947940 的 261378947940）
        :param callbacks: 可选回调字典：
            on_open(room_id)     连接成功
            on_chat(user, content)
            on_gift(user, gift_name, combo_count)
            on_like(user, count)
            on_member(user)
            on_social(user)      关注
            on_control(status)   直播间状态（3=已结束）
            on_close(reason)     连接关闭
            on_error(err)        异常
        :param cookie: 抖音登录 Cookie（有登录态才能收到礼物消息，空则用匿名 ttwid）
        :param proxy: 可选代理，绕过抖音对数据中心 IP 的风控。
            支持格式：http://user:pass@host:port / https://... / socks5://user:pass@host:port
            示例：socks5://user:pass@gateway.example.com:1080
        """
        self.live_id = str(live_id).strip()
        self.callbacks = callbacks or {}
        self._ttwid: str | None = None
        self._cookie: str = cookie or ""
        self._proxy = proxy or ""
        self._room_id: str | None = None
        self._ws: websocket.WebSocketApp | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._reconnect_attempts = 0
        self._wss_url: str | None = None
        # 2026-09-26 心跳状态（任务511 路线A）
        self._hb_thread: threading.Thread | None = None
        self._hb_stop = threading.Event()
        self._last_hb_at = 0.0
        self._hb_interval_s = _HEARTBEAT_DURATION_MS / 1000.0
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": _USER_AGENT})
        if self._proxy:
            # HTTP 出口尽量全走代理（含抓 ttwid / 解析 room_id）
            self._session.proxies.update({"http": self._proxy, "https": self._proxy})
            log.info("抖音客户端启用代理: %s", self._proxy.split("@")[-1] if "@" in self._proxy else self._proxy)

    # ---- 连接阶段 ----------------------------------------------------------

    def fetch_ttwid(self) -> str:
        if self._ttwid:
            return self._ttwid
        try:
            r = self._session.get(_BASE_URL + "/", timeout=10)
            r.raise_for_status()
            ttwid = r.cookies.get("ttwid")
        except Exception as e:
            raise ConnectionError(f"获取 ttwid 失败: {e}")
        if not ttwid:
            raise ConnectionError("响应中没有 ttwid cookie（可能需要代理/风控）")
        self._ttwid = ttwid
        log.info("ttwid 获取成功")
        return ttwid

    def _resolve_short_link(self, code: str) -> str | None:
        """v.douyin.com 短链码 → 真实直播间 id（跟随一次重定向取 Location）"""
        try:
            r = self._session.get(
                f"https://v.douyin.com/{code.strip('/')}/",
                headers={"User-Agent": _USER_AGENT},
                timeout=10,
                allow_redirects=False,
            )
            loc = r.headers.get("Location", "")
            m = re.search(r"live\.douyin\.com/([0-9A-Za-z]+)", loc)
            if m:
                return m.group(1)
        except Exception as e:
            log.debug("短链解析失败: %s", e)
        return None

    def resolve_room_id(self) -> str:
        if self._room_id:
            return self._room_id
        self.fetch_ttwid()
        # 非纯数字的 id 视为短链码，先解析成真实直播间 id
        if not self.live_id.isdigit():
            real = self._resolve_short_link(self.live_id)
            if real:
                log.info("短链 %s -> %s", self.live_id, real)
                self.live_id = real
        url = f"{_BASE_URL}/{self.live_id}"
        if self._cookie:
            cookie_header = self._cookie
        else:
            cookie_header = (f"ttwid={self._ttwid}; msToken={generate_ms_token()}; "
                             f"__ac_nonce={uuid.uuid4().hex[:16]}")
        headers = {
            "Cookie": cookie_header,
            "Referer": _BASE_URL + "/",
        }
        last_err = None
        for attempt in range(3):  # 偶尔会失败，重试几次
            try:
                r = self._session.get(url, headers=headers, timeout=10)
                if r.status_code == 404:
                    raise ConnectionError(
                        f"直播间不存在（404）：{url}，请确认直播间正在开播且链接正确")
                r.raise_for_status()
                m = re.search(r"roomId\\?[\"']?\s*[:=]\s*\\?[\"']?(\d{10,20})", r.text)
                if m:
                    self._room_id = m.group(1)
                    log.info("room_id=%s", self._room_id)
                    return self._room_id
                last_err = ("页面中未匹配到 roomId（直播间可能未开播，"
                            "或页面结构变化/风控拦截）")
            except ConnectionError:
                raise
            except Exception as e:
                last_err = str(e)
            time.sleep(0.8 * (attempt + 1))
        raise ConnectionError(f"解析房间 ID 失败: {last_err}")

    def build_wss_url(self) -> str:
        room_id = self.resolve_room_id()
        did = _rand_digits(19)
        ts = int(time.time() * 1000)
        wrds = _rand_digits(19)
        fh = _rand_digits(19)
        cursor = f"d-1_u-1_fh-{fh}_t-{ts}_r-1"
        internal_ext = (
            f"internal_src:dim|wss_push_room_id:{room_id}|wss_push_did:{did}"
            f"|first_req_ms:{ts}|fetch_time:{ts}|seq:1|wss_info:0-{ts}-0-0|wrds_v:{wrds}"
        )
        from urllib.parse import quote

        wss = (
            _WSS_HOST
            + "?app_name=douyin_web"
            + "&version_code=180800"
            + "&webcast_sdk_version=1.0.15.0"
            + "&update_version_code=1.0.15.0"
            + "&compress=gzip&device_platform=web&cookie_enabled=true"
            + "&screen_width=1536&screen_height=864&browser_language=zh-CN"
            + "&browser_platform=Win32&browser_name=Mozilla"
            + "&browser_version=" + quote("5.0 (Windows NT 10.0; Win64; x64) "
                                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                                          "Chrome/126.0.0.0 Safari/537.36")
            + "&browser_online=true&tz_name=Asia/Shanghai"
            + f"&cursor={cursor}"
            + f"&internal_ext={internal_ext}"
            + "&host=" + quote("https://live.douyin.com", safe="")
            + "&aid=6383&live_id=1&did_rule=3&endpoint=live_pc&support_wrds=1"
            + f"&user_unique_id={did}"
            + "&im_path=/webcast/im/fetch/&identity=audience"
            + "&need_persist_msg_count=15&insert_task_id=&live_reason="
            + f"&room_id={room_id}&heartbeatDuration={_HEARTBEAT_DURATION_MS}"
        )
        return wss

    # ---- 生命周期 ----------------------------------------------------------

    def connect(self, block: bool = False) -> None:
        """建立连接。默认在后台线程运行；block=True 时阻塞（用于调试）。"""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run_forever, daemon=True, name="douyin-live"
        )
        self._thread.start()
        if block:
            self._thread.join()

    def stop(self) -> None:
        self._running = False
        self._stop_heartbeat()
        ws = self._ws
        if ws:
            try:
                ws.close()
            except Exception:
                pass
        self._ws = None

    def _run_forever(self):
        while self._running:
            try:
                if not self._wss_url:
                    self._wss_url = sign_wss_url(self.build_wss_url())
                    log.debug("wss: %s", self._wss_url)
                self._connect_once()
                # 连接正常结束后（非主动停止），退避后重连
                if self._running:
                    self._backoff()
            except SignError as e:
                log.error("签名失败: %s", e)
                self._emit("on_error", e)
                self._backoff()
            except ConnectionError as e:
                log.warning("连接失败: %s", e)
                self._emit("on_error", e)
                self._backoff()
            except Exception as e:
                log.exception("未预期异常")
                self._emit("on_error", e)
                self._backoff()

    def _backoff(self):
        self._reconnect_attempts += 1
        delay = min(2 ** min(self._reconnect_attempts, 6), 30)
        log.info("%.1fs 后重连（第 %d 次）", delay, self._reconnect_attempts)
        for _ in range(int(delay * 10)):
            if not self._running:
                return
            time.sleep(0.1)

    def _ws_proxy_args(self) -> dict:
        """把 self._proxy 解析成 websocket-client run_forever 认识的代理参数。
        返回 kwargs（proxy_type / http_proxy_host / http_proxy_port / http_proxy_auth）。
        proxy_type 合法值：http / socks5 / socks4（socks 需已安装 PySocks）。
        """
        if not self._proxy:
            return {}
        from urllib.parse import urlparse, unquote
        try:
            p = urlparse(self._proxy)
            scheme = (p.scheme or "http").lower()
            host = p.hostname
            port = p.port or (443 if scheme == "https" else 1080 if scheme.startswith("socks") else 80)
            kwargs = {"http_proxy_host": host, "http_proxy_port": int(port)}
            if p.username:
                kwargs["http_proxy_auth"] = (
                    unquote(p.username), unquote(p.password or "")
                )
            if scheme in ("http", "https"):
                kwargs["proxy_type"] = "http"
            elif scheme in ("socks5", "socks5h", "socks"):
                kwargs["proxy_type"] = "socks5"
            elif scheme == "socks4":
                kwargs["proxy_type"] = "socks4"
            else:
                log.warning("未知代理协议 %s，按 http 处理", scheme)
                kwargs["proxy_type"] = "http"
            return kwargs
        except Exception as e:
            log.warning("解析代理失败（忽略代理直接连接）: %s", e)
            return {}

    def _connect_once(self):
        # 有登录 Cookie 时用完整 Cookie（能收到礼物消息），否则用匿名 ttwid
        cookie_str = self._cookie if self._cookie else f"ttwid={self._ttwid or ''}"
        headers = {
            "Cookie": cookie_str,
            "User-Agent": _USER_AGENT,
            "Origin": _BASE_URL,
        }
        self._ws = websocket.WebSocketApp(
            self._wss_url,
            header=headers,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        proxy_kwargs = self._ws_proxy_args()
        log.info("WebSocket 连接代理参数: %s", proxy_kwargs or "直连")
        self._ws.run_forever(ping_interval=20, ping_timeout=10, **proxy_kwargs)

    # ---- WebSocket 回调 ----------------------------------------------------

    def _on_open(self, ws):
        self._reconnect_attempts = 0
        log.info("WebSocket 已连接")
        self._start_heartbeat()
        self._emit("on_open", self._room_id or self.live_id)

    # ---- 心跳（2026-09-26 新增，任务511 路线A）------------------------------
    # 背景：抖音 IM 长连接的 keepalive 不是 WebSocket 协议层 ping，而是应用层
    #       PushFrame(payloadType="hb")。缺了它，服务端约 21s 后主动断链，
    #       表现是"Ws 已连接 -> 只收到房间快照 -> 21s 后 Connection lost -> 重连"，
    #       永远收不到 WebcastChatMessage（弹幕）。
    def _start_heartbeat(self):
        """连接建立后启动心跳线程（幂等：先停旧的）。"""
        self._stop_heartbeat()
        self._hb_stop = threading.Event()
        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True,
            name="douyin-hb-%s" % (self._room_id or self.live_id),
        )
        self._hb_thread.start()

    def _stop_heartbeat(self):
        try:
            if self._hb_stop:
                self._hb_stop.set()
        except Exception:
            pass
        self._hb_thread = None

    def _heartbeat_loop(self):
        """按 self._hb_interval_s 周期发 hb 帧，直到连接关闭/主动停止。"""
        stop = self._hb_stop
        interval = max(self._hb_interval_s, _HEARTBEAT_MIN_INTERVAL_S)
        log.info("心跳线程启动，间隔 %.1fs", interval)
        # 首次稍等，避免与首帧响应竞争
        if stop.wait(min(3.0, interval)):
            return
        while not stop.is_set() and self._running:
            ws = self._ws
            if ws is None:
                return
            try:
                frame = pw.build_push_frame(0, b"", "hb")
                ws.send(frame, opcode=websocket.ABNF.OPCODE_BINARY)
                self._last_hb_at = time.time()
                log.debug("已发心跳 hb")
            except Exception as e:
                log.debug("心跳发送失败（连接可能已断，交由重连处理）: %s", e)
                return
            if stop.wait(interval):
                return

    def _on_message(self, ws, message):
        try:
            package = pw.parse_push_frame(message)
            payload = package["payload"]
            # 服务端 compress=gzip 时 payload 为 gzip 压缩；做双重判断，防止误解压
            if package.get("payload_encoding") == "gzip" or payload[:2] == b"\x1f\x8b":
                try:
                    payload = gzip.decompress(payload)
                except Exception:
                    log.debug("payload 非 gzip，使用原始数据", exc_info=True)
            response = pw.parse_response(payload)
            # 服务端可下发心跳间隔（Response.heartbeatDuration=8，毫秒）→ 覆盖本地默认
            try:
                _hb = response.get("heartbeat_duration") or 0
                if _hb and abs(_hb / 1000.0 - self._hb_interval_s) > 1.0:
                    self._hb_interval_s = max(_hb / 1000.0, _HEARTBEAT_MIN_INTERVAL_S)
                    log.info("服务端下发心跳间隔 %dms → 本地调整为 %.1fs", _hb, self._hb_interval_s)
            except Exception:
                pass
            if response["need_ack"]:
                ack = pw.build_push_frame(
                    package["log_id"],
                    response["internal_ext"].encode("utf-8"),
                    "ack",
                )
                try:
                    ws.send(ack, opcode=websocket.ABNF.OPCODE_BINARY)
                except Exception:
                    pass
            for msg in response["messages"]:
                self._dispatch(msg["method"], msg["payload"])
        except Exception:
            log.exception("消息解析失败")

    def _on_error(self, ws, error):
        log.warning("WebSocket 错误: %s", error)

    def _on_close(self, ws, *args):
        self._stop_heartbeat()
        log.info("WebSocket 关闭")
        if self._running:
            self._emit("on_close", "连接断开，准备重连")

    # ---- 消息分发 ----------------------------------------------------------

    def _dispatch(self, method: str, payload: bytes):
        log.info("收到消息类型: %s (payload %d 字节)", method, len(payload))
        try:
            if method == "WebcastChatMessage":
                m = pw.parse_chat_message(payload)
                self._emit("on_chat", m["user"], m["content"])
            elif method == "WebcastGiftMessage":
                m = pw.parse_gift_message(payload)
                if not m.get("repeat_end") and m.get("combo_count", 1) > 1:
                    # 只跳过连击中间帧（repeat_end=0 且 combo>1），单个礼物不吞
                    return
                self._emit("on_gift", m["user"], m["gift"]["name"], m.get("combo_count", 1))
            elif method == "WebcastLikeMessage":
                m = pw.parse_like_message(payload)
                self._emit("on_like", m["user"], m.get("count", 1))
            elif method == "WebcastMemberMessage":
                m = pw.parse_member_message(payload)
                self._emit("on_member", m["user"])
            elif method == "WebcastSocialMessage":
                m = pw.parse_social_message(payload)
                self._emit("on_social", m["user"])
            elif method == "WebcastControlMessage":
                self._emit("on_control", payload)
        except Exception:
            log.warning("分发 %s 失败", method, exc_info=True)

    def _emit(self, name: str, *args):
        cb = self.callbacks.get(name)
        if cb:
            try:
                cb(*args)
            except Exception:
                log.exception("回调 %s 异常", name)


if __name__ == "__main__":
    # 命令行直连测试：python -m danmaku.douyin_live <直播间id>
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    def on_chat(user, content):
        print(f"[弹幕] {user.get('nick_name', '?')}: {content}")

    def on_gift(user, gift, combo):
        print(f"[礼物] {user.get('nick_name', '?')} 送出 {gift} x{combo}")

    client = DouyinLiveClient(
        sys_argv_live_id(), {"on_chat": on_chat, "on_gift": on_gift}
    )
    try:
        client.connect(block=True)
    except KeyboardInterrupt:
        client.stop()


def sys_argv_live_id() -> str:
    import sys
    if len(sys.argv) < 2:
        print("用法: python -m danmaku.douyin_live <直播间id或链接>")
        sys.exit(1)
    arg = sys.argv[1]
    m = re.search(r"live\.douyin\.com/(\d+)", arg)
    return m.group(1) if m else arg
