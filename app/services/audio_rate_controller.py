"""音频流控器：按帧时长（60ms）精确控制音频推送节奏

解决问题：TTS 一次性产出几十帧 opus 包，连续 send_bytes 把数据"灌"给设备，
设备音频缓冲区接收不过来就丢帧，导致只播放前几个字。

策略（参考 AI-XiaoPi 的 AudioRateController）：
1. 预缓冲 N 包（默认 5）直接立即发送
2. 剩余包进入队列，由后台协程按真实时间（每 60ms 推一包）发送
3. play_position 跟踪虚拟播放时间，确保节奏稳定

使用示例：
    rc = AudioRateController(ws, frame_duration_ms=60)
    await rc.start()                  # 启动后台发送协程（每个 ws 一个）
    await rc.send(opus_frames)        # 推一整段音频
    await rc.wait_drain()             # 等队列清空（用于 tts stop 之前）
    await rc.stop()                   # 关停
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Awaitable


class AudioRateController:
    """60ms 一帧精确推送。

    ws 必须是已 accept 的 starlette.websocket.WebSocket。
    """

    def __init__(self, ws, frame_duration_ms: int = 60, pre_buffer: int = 5):
        self.ws = ws
        self.frame_duration_ms = frame_duration_ms
        self.pre_buffer = pre_buffer
        self.queue: list[bytes] = []
        self.play_position_ms: float = 0.0  # 虚拟播放位置
        self.start_ts: float | None = None  # 第一次发送时记录
        self._task: asyncio.Task | None = None
        self._drain_event = asyncio.Event()
        self._drain_event.set()  # 初始为空状态
        self._sending = False  # send() 进行中标记（防空队列误置 drain 事件）
        self._stop = False
        # 序列号（仅日志）
        self.sent_count = 0

    def _now_ms(self) -> float:
        if self.start_ts is None:
            return 0.0
        return (time.time() - self.start_ts) * 1000.0

    async def _do_send(self, pkt: bytes) -> None:
        """真正的 send_bytes 包一层 try/except"""
        try:
            await self.ws.send_bytes(pkt)
            self.sent_count += 1
        except Exception:
            # ws 已断，停止后续推送
            self._stop = True
            raise

    async def _send_loop(self) -> None:
        """后台协程：按真实时间节奏发送队列里的包"""
        try:
            while not self._stop:
                if not self.queue:
                    # 队列空 → 设置 drain 事件，短暂 sleep 防 busy loop
                    # 修复（2026-08-29）：send() 预缓冲直发期间队列暂时为空，
                    # 此处误置 drain 会让 wait_drain 秒过 → tts_stop 提前发出 →
                    # 设备只播开头几个字。用 _sending 标记保护。
                    if not self._sending:
                        self._drain_event.set()
                    await asyncio.sleep(0.01)
                    continue

                pkt = self.queue[0]
                # 节奏控制：等到 play_position 时刻才推
                while True:
                    now = self._now_ms()
                    wait_ms = self.play_position_ms - now
                    if wait_ms <= 0:
                        break
                    # 等到时刻（允许被 cancel）
                    try:
                        await asyncio.sleep(wait_ms / 1000.0)
                    except asyncio.CancelledError:
                        raise

                # 时刻到：推包 + 推后游标
                self.queue.pop(0)
                try:
                    await self._do_send(pkt)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # ws 断
                    self.queue.clear()
                    self._drain_event.set()
                    return

                self.play_position_ms += self.frame_duration_ms

                # 队列已空 → 标记 drain
                if not self.queue:
                    self._drain_event.set()
        except asyncio.CancelledError:
            # 主动 stop
            return
        except Exception:
            return

    async def start(self) -> None:
        """启动后台发送协程。可以在第一个 send 之前或之后调用。"""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._send_loop())

    async def stop(self) -> None:
        """关停后台协程并清空队列"""
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self.queue.clear()
        self._drain_event.set()

    def reset(self) -> None:
        """新一轮发送前重置（清空队列 + 游标归零 + start_ts 重设）"""
        self.queue.clear()
        self.play_position_ms = 0.0
        self.start_ts = time.time()
        self.sent_count = 0
        self._drain_event.set()

    async def send(self, opus_frames: list[bytes]) -> int:
        """推一整段音频：仅在队列为空（新一段音频开头）时，前 pre_buffer 包
        直接立即发；否则整段按序入队，严格按 60ms 节奏推送。

        修复：旧逻辑每次都预缓冲前 N 包，导致后一句的前 N 包插队到
        前一句剩余包之前，音频乱序 → 断续。

        返回：实际直接推的包数。
        """
        if not opus_frames:
            return 0

        # 第一次 send 时初始化 start_ts（从此刻起算虚拟播放时间）
        if self.start_ts is None:
            self.start_ts = time.time()

        # 确保后台协程在跑
        await self.start()

        # 标记"正在灌入音频"——防止 _send_loop 在预缓冲直发期间
        # 因队列暂时为空而误置 drain 事件（竞态导致 tts_stop 提前）
        self._sending = True
        try:
            # 标记队列非空
            self._drain_event.clear()

            # 预缓冲：仅当队列为空时，前 N 包直接立即发（跳启新段）
            # 队列非空说明上一段的包还在排队，此时绝不能插队
            if not self.queue:
                # 关键修复（2026-08-29 第三轮）：虚拟时钟对齐。
                # play_position_ms 只按帧数累加，上段发完后停在旧时刻；
                # 若两段间隔较长（弹幕间隔 20-30s），新段所有帧的
                # "预定时刻"都已过去 → _send_loop 判定不用等待 →
                # 整段瞬间灌出 → 设备小缓冲溢出只播开头 300ms。
                # 空闲超过 200ms 视为新一段，游标拉回当前时间。
                lag_ms = self._now_ms() - self.play_position_ms
                if lag_ms > 200:
                    self.play_position_ms = self._now_ms()

                n_pre = min(self.pre_buffer, len(opus_frames))
                for pkt in opus_frames[:n_pre]:
                    try:
                        await self._do_send(pkt)
                    except Exception:
                        return self.sent_count
                # 直发的预缓冲帧也占用播放时间线（300ms），
                # 后台从 now+300ms 开始发第 6 帧，设备播完正好接上
                self.play_position_ms += n_pre * self.frame_duration_ms
                pending_start = n_pre
            else:
                pending_start = 0

            # 剩余包进队列（保持全局发送顺序）
            for pkt in opus_frames[pending_start:]:
                self.queue.append(pkt)
        finally:
            self._sending = False

        return pending_start

    async def wait_drain(self, timeout: float = 30.0) -> None:
        """等队列清空（tts stop 之前调用）"""
        try:
            await asyncio.wait_for(self._drain_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            # 超时也继续（不能让设备永远等）
            pass
