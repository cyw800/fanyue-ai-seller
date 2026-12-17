# -*- coding: utf-8 -*-
"""固件烧录包生成服务（flash package）
==========================================

职责：把「所选开发板型号 + 屏幕」编译成一个客户可以双击就跑的离线烧录包（.zip）。

本模块的定位：**离线烧录包（通道二 / 兜底通道）**
------------------------------------------------
设备插在**客户自己那台 Windows 电脑**上（CH340 串口），而本站跑在云端服务器上，
服务器没有 USB 口 —— 串口读写只能发生在客户浏览器本地。所以本站同时提供两条通道：

    [通道一 · 在线烧录 · av100 起]  浏览器 Web Serial + esptool-js 直连本地串口写芯片
    [通道二 · 离线烧录包 · 本模块]   服务端打包 zip → 客户下载到插设备的电脑 → 双击 一键烧录.bat

通道一需要 Chrome / Edge 桌面版；Safari、手机浏览器、或客户电脑没装 Chrome 时，回退通道二。
两条通道共用 ``firmware_catalog`` 的参数矩阵与同一份 bin，烧出来的字节完全一致。

包里有什么
----------
::

    凡越烧录包_ESP32-S3_2.0寸_20260907/
    ├── 一键烧录.bat          ← 客户只需要双击这个
    ├── flash.py              ← 真正干活的脚本（被 bat 调起）
    ├── 固件/
    │   └── fanyue_lcd_2_0_st7789_240x320.bin
    ├── wheels/               ← 离线依赖（esptool + pyserial），免联网
    ├── 说明.txt              ← 给客户看的图文步骤
    └── package.json          ← 参数清单 + md5（脚本启动时自校验）

为什么把 wheels 打进包里
------------------------
客户电脑可能没 Python、没网、或 pip 源不通。包里带离线 wheel，
flash.py 会用自带的 wheels 目录直接 ``pip install --no-index``，全程不需要网络。

为什么烧录前要 erase-flash
--------------------------
旧设备的 NVS 里存着上一版固件的配置（WiFi、激活状态、板型缓存）。
不清掉的话新固件起来读到的还是旧板型参数，表现为**黑屏或反复重启**。
所以流程固定为：探测芯片 → 全片擦除 → 写入 → 读 MAC 验证。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path

from app.services import firmware_catalog as catalog

logger = logging.getLogger(__name__)

# 打包产物的临时落盘目录（相对 app/ 上级）
_PACKAGE_CACHE_DIR = Path("/tmp/fanyue_flash_pkg")


# ============================================================================
# 一、固件文件定位与校验
# ============================================================================


def firmware_dir() -> Path:
    """返回固件 bin 的存放目录（app/firmware/）。"""
    return Path(__file__).resolve().parent.parent / catalog.FIRMWARE_DIR_NAME


def locate_firmware(fw_key: str) -> Path:
    """按固件键找到 bin 文件；找不到抛 FileNotFoundError。"""
    meta = catalog.FIRMWARE_FILES.get(fw_key)
    if not meta:
        raise FileNotFoundError(f"固件清单里没有 {fw_key}")
    path = firmware_dir() / meta["filename"]
    if not path.is_file():
        raise FileNotFoundError(f"固件文件不存在：{path}")
    return path


def file_md5(path: Path, chunk: int = 1 << 20) -> str:
    """流式计算 md5（固件约 9MB，一次性读进内存也还行，但流式更稳）。"""
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def verify_firmware(fw_key: str) -> dict:
    """核验固件文件的存在性、大小与 md5。

    供管理后台「固件体检」与部署脚本调用。返回：::

        {"ok": True,  "key","filename","size","md5","catalog_md5"}
        {"ok": False, "key","error"}
    """
    meta = catalog.FIRMWARE_FILES.get(fw_key)
    if not meta:
        return {"ok": False, "key": fw_key, "error": f"固件清单里没有 {fw_key}"}

    try:
        path = locate_firmware(fw_key)
    except FileNotFoundError as exc:
        return {"ok": False, "key": fw_key, "error": str(exc)}

    real_size = path.stat().st_size
    real_md5 = file_md5(path)
    expected_md5 = (meta.get("md5") or "").strip()

    # md5 允许为空/占位（部署脚本首次回填前），此时只报大小
    if expected_md5 and real_md5 != expected_md5:
        return {
            "ok": False,
            "key": fw_key,
            "filename": meta["filename"],
            "error": f"固件校验不通过：md5 期望 {expected_md5}，实际 {real_md5}",
            "size": real_size,
            "md5": real_md5,
            "catalog_md5": expected_md5,
        }

    return {
        "ok": True,
        "key": fw_key,
        "filename": meta["filename"],
        "display_name": meta.get("display_name", ""),
        "version": meta.get("version", ""),
        "size": real_size,
        "md5": real_md5,
        "catalog_md5": expected_md5,
    }


def verify_all() -> list[dict]:
    """核验全部固件，给后台「固件体检」列表用。"""
    return [verify_firmware(k) for k in catalog.FIRMWARE_FILES]


# ============================================================================
# 一·B、在线烧录（Web Serial）参数下发
# ============================================================================


def online_plan(board_key: str, screen_key: str, raw_base: str = "/client") -> dict:
    """给「网页在线烧录」用的参数包（av100）。

    与 ``build_package`` 的区别：这里**不打包、不返回固件字节**，
    只返回浏览器 esptool-js 需要的全部参数 + 固件下载地址与指纹。
    固件字节由前端单独向 ``<raw_base>/firmware/raw`` 取（浏览器需自己算 md5，
    所以必须让前端拿到一份可流式读取的响应）。

    ``raw_base``：客户端页传 ``/client``，管理后台传 ``/cyw800``。

    返回::

        {"ok": True, "board": {...}, "screen": {...}, "esptool": {...},
         "firmware": {"key","filename","display_name","version",
                      "size","size_text","md5","url"}}
        {"ok": False, "error": "中文原因"}
    """
    plan = catalog.resolve(board_key, screen_key)
    if not plan.get("ok"):
        return {"ok": False, "error": plan.get("error") or "板型/屏幕组合无效"}

    fw_key = plan["firmware"]["key"]
    chk = verify_firmware(fw_key)
    if not chk.get("ok"):
        return {"ok": False, "error": chk.get("error") or f"固件 {fw_key} 不可用"}

    # 用**真实文件**的 md5/size，避免清单写错导致浏览器校验失败
    plan["firmware"]["size"] = chk["size"]
    plan["firmware"]["md5"] = chk["md5"]
    plan["firmware"]["size_text"] = human_size(chk["size"])
    plan["firmware"]["url"] = (
        f"{raw_base}/firmware/raw?board={urllib.parse.quote(board_key)}"
        f"&screen={urllib.parse.quote(screen_key)}"
    )
    return plan


def read_firmware_bytes(fw_key: str) -> bytes:
    """读出固件 bin 的全部字节（在线烧录用）。找不到抛 FileNotFoundError。"""
    path = locate_firmware(fw_key)
    return path.read_bytes()


# ============================================================================
# 二、烧录包内容生成
# ============================================================================


def _package_name(board: dict, screen: dict) -> str:
    """生成包目录名（中文可读，避免特殊字符）。"""
    raw = f"凡越烧录包_{board['short']}_{screen['short']}"
    safe = raw.replace(" ", "_").replace("/", "_").replace("\\", "_")
    return safe


def content_disposition(filename: str, fallback_ext: str = ".zip") -> str:
    """把（可能含中文的）文件名编成合法的 Content-Disposition 值。

    HTTP 响应头只能是 latin-1，直接塞中文会在 Starlette 写头时报
    ``UnicodeEncodeError: 'latin-1' codec can't encode`` 并变成 500。
    按 RFC 6266/5987 给出两个 filename：

    - ``filename=``  纯 ASCII 降级名，给老浏览器兜底；
    - ``filename*=`` UTF-8 百分号编码，现代浏览器优先用它，中文名能保住。

    ``fallback_ext``：ASCII 降级名在丢掉原扩展名后要补的扩展名。
    烧录包是 .zip（默认）；``/firmware/raw`` 下发的是裸固件，传 ``.bin``，
    否则会拼出 ``xxx.bin.zip`` 这种误导性文件名（用户存盘后会以为还要解压）。
    """
    ext = fallback_ext if fallback_ext.startswith(".") else ("." + fallback_ext)
    # 先把原扩展名剥掉再净化，避免 "凡越固件.bin" 净化成 "____.bin"→strip("_")→".bin" 这种空主名
    stem, dot, _old_ext = filename.rpartition(".")
    if not dot or not stem:
        stem = filename
    ascii_name = "".join(
        ch if (ch.isascii() and ch.isalnum()) or ch in "._-" else "_"
        for ch in stem
    ).strip("._-")
    if not ascii_name:
        ascii_name = "firmware_package"
    if not ascii_name.lower().endswith(ext.lower()):
        ascii_name += ext

    quoted = urllib.parse.quote(filename, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"


def _flash_bat(plan: dict, folder: str) -> str:
    """生成 Windows 一键烧录 bat。

    设计要点：
    - ``chcp 65001`` 让中文正常显示（否则全是乱码，客户会以为坏了）
    - ``%~dp0`` 定位到 bat 自己所在目录，客户放哪都行
    - 找 Python 的顺序：包内便携版 → 系统 py 启动器 → PATH 里的 python
    - 全程不联网（依赖来自包内 wheels/）
    - 最后 ``pause``，失败时窗口不闪退，客户能看清报错
    """
    chip = plan["esptool"]["chip"]
    return f"""@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

title 凡越固件烧录工具 - {plan['board']['label']} / {plan['screen']['label']}

echo ============================================================
echo   凡越 AI 直播设备 - 固件烧录工具
echo ------------------------------------------------------------
echo   开发板型号 : {plan['board']['label']}
echo   屏幕       : {plan['screen']['label']}
echo   芯片       : {chip}
echo   固件版本   : {plan['firmware']['version']}
echo ============================================================
echo.

set "PYEXE="
if exist "%~dp0python\\python.exe" set "PYEXE=%~dp0python\\python.exe"
if not defined PYEXE (
    py -3 --version >nul 2>&1 && set "PYEXE=py -3"
)
if not defined PYEXE (
    python --version >nul 2>&1 && set "PYEXE=python"
)
if not defined PYEXE (
    echo [错误] 这台电脑没有找到 Python。
    echo        请先安装 Python 3.8 或更高版本：https://www.python.org/downloads/
    echo        安装时务必勾选 "Add Python to PATH"。
    echo.
    pause
    exit /b 1
)

echo [信息] 使用的 Python: !PYEXE!
echo.
!PYEXE! "%~dp0flash.py"
set "RC=!errorlevel!"

echo.
if "!RC!"=="0" (
    echo ============================================================
    echo   烧录完成！请按一下设备上的 RST 复位键，屏幕应正常点亮。
    echo ============================================================
) else (
    echo ============================================================
    echo   烧录失败（错误码 !RC!），请把上面的报错内容截图给客服。
    echo ============================================================
)
echo.
pause
"""


def _flash_py(plan: dict, folder: str) -> str:
    """生成真正执行烧录的 Python 脚本。

    复用项目既有的 ``xiaozhi-esp32-flash`` 烧录逻辑，并按所选板型参数化：
    探测芯片 → 全片擦除 → 写 merged bin 到 0x0 → 读 MAC 验证。
    """
    e = plan["esptool"]
    fw = plan["firmware"]
    board = plan["board"]
    screen = plan["screen"]

    return f'''# -*- coding: utf-8 -*-
"""凡越固件烧录脚本（自动生成，请勿手工修改）

开发板型号 : {board["label"]}
屏幕       : {screen["label"]}
芯片       : {e["chip"]}
固件       : {fw["filename"]}  (v{fw["version"]}, md5 {fw["md5"]})

烧录流程：探测芯片 → 全片擦除 → 写固件到 {e["flash_addr"]} → 读 MAC 验证
"""

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

# ===== 本包固定参数（由服务端按所选型号生成，不要改） =====
CHIP       = {e["chip"]!r}
BAUD       = {e["baud"]}
FALLBACK   = 115200
FLASH_MODE = {e["flash_mode"]!r}
FLASH_SIZE = {e["flash_size"]!r}
FLASH_FREQ = {e["flash_freq"]!r}
FLASH_ADDR = {e["flash_addr"]!r}
FW_NAME    = {fw["filename"]!r}
FW_MD5     = {fw["md5"]!r}

HERE = Path(__file__).resolve().parent
FW_PATH = HERE / "固件" / FW_NAME
WHEELS = HERE / "wheels"

G = "\\033[92m"; R = "\\033[91m"; Y = "\\033[93m"; B = "\\033[94m"; X = "\\033[0m"


def log(tag, msg, c=B):
    print(f"{{c}}[{{tag}}]{{X}} {{msg}}", flush=True)


def pause_exit(code):
    try:
        input("\\n按回车键关闭窗口...")
    except Exception:
        pass
    sys.exit(code)


# ---------- 1. 准备 esptool（优先离线 wheels，免联网） ----------

def ensure_esptool():
    """确保 esptool 可用。先试已装的，没有再离线安装包内 wheels。"""
    try:
        import esptool  # noqa
        log("依赖", "本机已有 esptool，跳过安装", G)
        return [sys.executable, "-m", "esptool"]
    except ImportError:
        pass

    log("依赖", "未检测到 esptool，正在从包内离线安装…", Y)
    cmd = [sys.executable, "-m", "pip", "install", "--no-index",
           "--find-links", str(WHEELS), "esptool", "pyserial"]
    try:
        subprocess.check_call(cmd)
    except Exception:
        # 离线失败时退回联网安装（客户有网也能救场）
        log("依赖", "离线安装失败，尝试联网安装（使用国内镜像）…", Y)
        try:
            subprocess.check_call([
                sys.executable, "-m", "pip", "install", "esptool", "pyserial",
                "-i", "https://mirrors.aliyun.com/pypi/simple/",
            ])
        except Exception as exc:
            log("依赖", f"esptool 安装失败：{{exc}}", R)
            pause_exit(2)
    log("依赖", "esptool 安装完成", G)
    return [sys.executable, "-m", "esptool"]


# ---------- 2. 找到设备串口 ----------

def pick_port(esp):
    """列出所有串口让客户选，默认第 2 个（CH340 的第 1 个是日志口，烧录要用 TTL 口）。"""
    try:
        from serial.tools import list_ports
    except ImportError:
        log("串口", "无法枚举串口，请手工在下方输入（如 COM7）", Y)
        return input("请输入串口号（如 COM7）: ").strip()

    ports = list(list_ports.comports())
    if not ports:
        log("串口", "没有检测到任何串口设备！", R)
        print("    请检查：")
        print("    1) 设备的 USB 线是否插好（要插数据口，不是只供电的口）")
        print("    2) 驱动是否装好（CH340 驱动）")
        print("    3) 设备电源是否打开")
        pause_exit(3)

    print()
    print("检测到以下串口：")
    for i, p in enumerate(ports, 1):
        print(f"  {{i}}. {{p.device}}   {{p.description}}")

    if len(ports) >= 2:
        print()
        print("  提示：CH340 芯片会有两个口，第 1 个是「USB Serial Monitor」")
        print("        只能看日志，不能烧录；烧录请选带「USB Serial」或排在")
        print("        后面的那个（通常是第 2 个）。")

    print()
    sel = input(f"请选择串口编号 [1-{{len(ports)}}，直接回车选 {{len(ports)}}]: ").strip()
    if not sel:
        return ports[-1].device
    try:
        idx = int(sel) - 1
        if 0 <= idx < len(ports):
            return ports[idx].device
    except ValueError:
        pass
    log("串口", "输入无效，使用最后一个串口", Y)
    return ports[-1].device


# ---------- 3. 固件完整性校验 ----------

def check_firmware():
    if not FW_PATH.is_file():
        log("固件", f"找不到固件文件：{{FW_PATH}}", R)
        pause_exit(4)
    if FW_MD5:
        h = hashlib.md5()
        with open(FW_PATH, "rb") as f:
            for blk in iter(lambda: f.read(1 << 20), b""):
                h.update(blk)
        if h.hexdigest() != FW_MD5:
            log("固件", "固件文件损坏（md5 不匹配），请不要继续烧录！", R)
            log("固件", f"  期望 {{FW_MD5}}", R)
            log("固件", f"  实际 {{h.hexdigest()}}", R)
            pause_exit(5)
    log("固件", f"校验通过：{{FW_NAME}} ({{FW_PATH.stat().st_size}} 字节)", G)


# ---------- 4. 烧录三步 ----------

def run(esp, args, desc):
    log("执行", desc)
    proc = subprocess.run(esp + args)
    return proc.returncode == 0


def check_chip(esp, port):
    log("探测", f"确认芯片是否为 {{CHIP}} …")
    if run(esp, ["--chip", CHIP, "--port", port, "--baud", str(BAUD), "chip-id"],
           "读取芯片 ID"):
        return True
    log("探测", f"{{FALLBACK}} 波特率重试…", Y)
    if run(esp, ["--chip", CHIP, "--port", port, "--baud", str(FALLBACK), "chip-id"],
           "读取芯片 ID（降速）"):
        return True
    print()
    log("探测", "连不上设备，请依次排查：", R)
    print("    1) 换一个串口再试（见上面第 2 个口的提示）")
    print("    2) 按住设备上的 BOOT 键不放，再插一次 USB，然后松手重跑")
    print("    3) 换一根 USB 数据线（有些线只能充电）")
    print("    4) 确认设备电源已打开")
    return False


def erase(esp, port, baud):
    log("擦除", "清空 flash（会删掉旧的 WiFi 与配置，属正常）…")
    return run(esp, ["--chip", CHIP, "--port", port, "--baud", str(baud), "erase-flash"],
               "全片擦除")


def write(esp, port, baud):
    log("烧录", f"写入固件到 {{FLASH_ADDR}}，约 30-60 秒，请勿拔线…")
    return run(esp, [
        "--chip", CHIP, "--port", port, "--baud", str(baud),
        "write-flash",
        "--flash-mode", FLASH_MODE,
        "--flash-size", FLASH_SIZE,
        "--flash-freq", FLASH_FREQ,
        FLASH_ADDR, str(FW_PATH),
    ], "写入固件")


def read_mac(esp, port):
    log("验证", "读取设备 MAC 地址确认通讯正常…")
    return run(esp, ["--chip", CHIP, "--port", port, "--baud", str(FALLBACK), "read-mac"],
               "读 MAC")


# ---------- main ----------

def main():
    print()
    log("型号", "{board["label"]} / {screen["label"]}", G)
    print()

    check_firmware()
    esp = ensure_esptool()
    port = pick_port(esp)
    log("串口", f"使用 {{port}}", G)
    print()

    if not check_chip(esp, port):
        pause_exit(6)

    baud = BAUD
    if not erase(esp, port, baud):
        log("擦除", "擦除失败，降速重试…", Y)
        baud = FALLBACK
        if not erase(esp, port, baud):
            pause_exit(7)

    if not write(esp, port, baud):
        log("烧录", "写入失败，降速重试…", Y)
        baud = FALLBACK
        if not write(esp, port, baud):
            pause_exit(8)

    time.sleep(2)
    read_mac(esp, port)

    print()
    log("完成", "固件已写入。请按设备上的 RST 键重启。", G)
    pause_exit(0)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        log("中止", "已取消", Y)
        sys.exit(130)
'''


def _readme(plan: dict) -> str:
    """给客户看的纯文本说明（bat 里已经有一份，这份是备查）。"""
    board = plan["board"]
    screen = plan["screen"]
    fw = plan["firmware"]
    return f"""凡越 AI 直播设备 - 固件烧录说明
================================================

【本次烧录配置】
  开发板型号：{board["label"]}
  屏幕型号  ：{screen["label"]}
  芯片型号  ：{board["chip"]}
  固件版本  ：{fw["version"]}
  固件文件  ：{fw["filename"]}

【操作步骤】
  1. 把设备的 USB 线插到这台电脑上（要插数据口）
  2. 打开设备电源
  3. 双击本文件夹里的「一键烧录.bat」
  4. 按提示选择串口（不知道选哪个就直接回车，用默认的）
  5. 等待出现「烧录完成」，约 30-60 秒
  6. 按一下设备上的 RST 复位键，屏幕应正常点亮

【常见问题】

  Q: 提示「没有检测到任何串口设备」
  A: 依次检查——
     · USB 线是否插的是数据口（有些线只能充电，换一根试试）
     · CH340 驱动是否安装（网上搜「CH340 驱动」下载安装）
     · 设备电源是否已打开

  Q: 提示「Failed to connect」连不上
  A: · 换另一个串口再试（CH340 有两个口，烧录要用第 2 个）
     · 按住设备上的 BOOT 键不放，再插一次 USB，松手后重跑
     · 换一根 USB 数据线

  Q: 提示「Invalid head of packet」
  A: 通讯不稳，脚本会自动降速到 115200 重试；若仍失败，
     请换一根更短、质量更好的 USB 线。

  Q: 烧录成功但屏幕不亮
  A: · 确认烧的固件和实际屏幕尺寸一致（本包是 {screen["label"]}）
     · 检查屏幕排线是否插紧
     · 按一下 RST 键

【关于擦除】
  脚本会先清空整块 flash（erase-flash），这会删掉设备上的
  旧 WiFi 配置和激活状态，属正常操作，烧完重新配网即可。

生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
"""


def _package_json(plan: dict) -> str:
    """包内参数清单，便于排障时核对客户到底烧了什么。"""
    board = plan["board"]
    screen = plan["screen"]
    fw = plan["firmware"]
    return json.dumps({
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "product": "凡越 AI 直播设备固件烧录包",
        "board": {
            "key": board["key"], "label": board["label"],
            "chip": board["chip"], "flash_size": board["flash_size"],
            "board_key": board["board_key"],
        },
        "screen": {
            "key": screen["key"], "label": screen["label"],
            "driver": screen["driver"], "resolution": screen["resolution"],
            "kconfig": screen["kconfig"],
        },
        "firmware": {
            "key": fw["key"], "filename": fw["filename"],
            "version": fw["version"], "size": fw["size"], "md5": fw["md5"],
        },
        "esptool": plan["esptool"],
        "steps": ["chip-id", "erase-flash", "write-flash@0x0", "read-mac"],
    }, ensure_ascii=False, indent=2)


# ============================================================================
# 三、打包主入口
# ============================================================================


def build_package(board_key: str, screen_key: str) -> dict:
    """按所选（开发板型号, 屏幕）生成烧录包。

    返回：::

        {"ok": True,  "data": bytes, "filename": "凡越烧录包_xxx.zip", "size": 123, "plan": {...}}
        {"ok": False, "error": "给用户看的中文原因"}

    内存里直接生成 zip 字节流，由路由以 ``Response`` 流式返回，无需落盘、无需清理。
    """
    plan = catalog.resolve(board_key, screen_key)
    if not plan.get("ok"):
        return {"ok": False, "error": plan.get("error", "参数不合法")}

    fw_key = plan["firmware"]["key"]

    # 固件必须先在服务端校验通过，避免把损坏的 bin 打进包里（烧进去就是砖）
    check = verify_firmware(fw_key)
    if not check.get("ok"):
        return {
            "ok": False,
            "error": f"{check.get('error', '固件校验失败')}。请联系技术处理。",
        }

    # 以真实文件的 md5 覆盖清单值，保证包内与包外一致
    plan["firmware"]["md5"] = check["md5"]
    plan["firmware"]["size"] = check["size"]

    try:
        fw_path = locate_firmware(fw_key)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}

    folder = _package_name(plan["board"], plan["screen"])
    zip_name = f"{folder}_{datetime.now().strftime('%Y%m%d')}.zip"
    wheels_dir = firmware_dir() / "wheels"

    buf = io.BytesIO()
    try:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # 1) 用户唯一需要点的文件
            zf.writestr(f"{folder}/一键烧录.bat", _flash_bat(plan, folder).encode("utf-8"))
            # 2) 真正干活的脚本
            zf.writestr(f"{folder}/flash.py", _flash_py(plan, folder).encode("utf-8"))
            # 3) 固件本体
            zf.write(fw_path, f"{folder}/固件/{fw_path.name}")
            # 4) 说明与参数清单
            zf.writestr(f"{folder}/说明.txt", _readme(plan).encode("utf-8"))
            zf.writestr(f"{folder}/package.json", _package_json(plan).encode("utf-8"))
            # 5) 离线依赖 wheels（可选：服务器上放了就打进去）
            if wheels_dir.is_dir():
                for whl in sorted(wheels_dir.glob("*.whl")):
                    zf.write(whl, f"{folder}/wheels/{whl.name}")
    except Exception as exc:  # noqa: BLE001
        logger.exception("生成烧录包失败")
        return {"ok": False, "error": f"打包失败：{exc}"}

    data = buf.getvalue()
    logger.info("已生成烧录包 %s（%d 字节）", zip_name, len(data))
    return {
        "ok": True,
        "data": data,
        "filename": zip_name,
        "size": len(data),
        "plan": plan,
    }


def health() -> dict:
    """给后台「固件体检」用的总览：目录、文件、可用性。"""
    fdir = firmware_dir()
    wheels = fdir / "wheels"
    whl_list = sorted(p.name for p in wheels.glob("*.whl")) if wheels.is_dir() else []
    checks = verify_all()
    return {
        "dir": str(fdir),
        "dir_exists": fdir.is_dir(),
        "wheels": whl_list,
        "wheels_count": len(whl_list),
        "firmwares": checks,
        "all_ok": all(c.get("ok") for c in checks) if checks else False,
    }


def human_size(n: int) -> str:
    """把字节数转成 MB 显示，模板里用。"""
    try:
        return f"{int(n) / 1048576:.1f} MB"
    except Exception:  # noqa: BLE001
        return "-"
