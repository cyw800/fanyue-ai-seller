# -*- coding: utf-8 -*-
"""固件烧录目录（firmware catalog）
======================================

集中定义「开发板型号 × 屏幕」的烧录参数矩阵，供管理后台与客户中心共用。

为什么需要这一层？
------------------
设备是插在客户自己那台 Windows 电脑上的（CH340 串口），云端服务器没有 USB 口，
**串口读写只能发生在客户浏览器本地**。本项目提供两条通道，参数完全共用：

  1) **在线烧录（av100 起）**：客户浏览器用 Web Serial 直连 CH340，esptool-js 在本地把固件写进芯片，
     全程不经过服务器传输串口数据，只是从本站下载一次固件字节流（约 9MB）。
     需要 Chrome / Edge 桌面版（≥89），Safari 与手机浏览器不支持 → 自动回退通道 2。
  2) **离线烧录包**：服务端按所选型号打包成 zip，客户下载到本机双击 ``一键烧录.bat`` 自动烧，
     依赖 Python 本地环境，兼容所有浏览器。

无论走哪条通道，写进芯片的字节与参数都必须一致 —— 所以两者都从本模块取参数。

烧录包要正确，必须知道三件事：
  1) 芯片型号（esp32s3 / esp32c3）—— 决定 esptool --chip 参数
  2) flash 容量（16MB / 4MB）—— 决定 esptool --flash-size 参数
  3) 用哪一份 merged bin —— 屏幕驱动不同，固件里编译进去的引脚与初始化不同，选错=黑屏

本模块就是这三个事实的**唯一事实源**，页面只做展示，参数一律由这里出。

数据来源（均经生产固件工程实证）
-------------------------------
- 板型在固件工程 ``main/Kconfig.projbuild`` 的 ``Board Type`` choice 里定义；
- 屏幕在 ``LCD Type`` / ``OLED Type`` choice 里定义；
- 二者组合后由 ``main/boards/<板型>/config.h`` 决定实际像素与驱动 IC。
"""

from __future__ import annotations

# ============================================================================
# 一、开发板型号
# ============================================================================
# key          内部标识（路由与 API 用，不要随意改）
# label        界面显示名
# chip         esptool --chip 参数
# flash_size   esptool --flash-size 参数
# baud         首选波特率（失败自动降 115200，见 flash 脚本）
# board_key    固件工程 Kconfig 里的 BOARD_TYPE_* 标识（仅供参考/排障）
# screen_kind  该板型支持的屏幕大类：lcd / oled
# note         界面上的补充说明

BOARDS: dict[str, dict] = {
    # av114 新增：星知 Cube 2.0 成品机（当前主力出货机型）
    #   ⚠️ 与下面的「面包板接线 · LCD」是**两块不同的板**，虽然都用 2.0 寸 240×320 ST7789 屏：
    #      板型串一个是 xingzhi-cube-2.0-wifi，一个是 bread-compact-wifi-lcd；
    #      引脚、按键（成品机是 ADC 单通道电阻分压音量键）、I2S 参数、分区表都不同。
    #      固件**绝不能互刷** —— 刷错就是黑屏 / 没声音 / 按键失效。
    #   本次登记的固件 = av99（四故障收敛版，修复了声音、花屏、音量键）。
    "esp32s3_n16r8_xingzhi_cube_20": {
        "key": "esp32s3_n16r8_xingzhi_cube_20",
        "label": "ESP32-S3 N16R8（星知 Cube 2.0 · 成品机）",
        "short": "星知 Cube 2.0",
        "chip": "esp32s3",
        "flash_size": "16MB",
        "baud": 460800,
        "board_key": "BOARD_TYPE_XINGZHI_CUBE_2_0",
        "screen_kind": "lcd",
        "note": "2.0 寸彩屏成品机（星知 Cube 2.0）；整片 9.5MB 烧 0x0，含全屏时钟屏保 + 品牌字",
    },
    "esp32s3_n16r8_lcd": {
        "key": "esp32s3_n16r8_lcd",
        "label": "ESP32-S3 N16R8（面包板接线 · LCD）",
        "short": "ESP32-S3 + LCD",
        "chip": "esp32s3",
        "flash_size": "16MB",
        "baud": 460800,
        "board_key": "BOARD_TYPE_BREAD_COMPACT_WIFI_LCD",
        "screen_kind": "lcd",
        "note": "带 LCD 屏的面包板接线板型，支持 1.8 / 2.0 寸等 SPI 屏",
    },
    "esp32s3_n16r8_oled": {
        "key": "esp32s3_n16r8_oled",
        "label": "ESP32-S3 N16R8（面包板接线 · OLED）",
        "short": "ESP32-S3 + OLED",
        "chip": "esp32s3",
        "flash_size": "16MB",
        "baud": 460800,
        "board_key": "BOARD_TYPE_BREAD_COMPACT_WIFI",
        "screen_kind": "oled",
        "note": "小屏 OLED 版本（128×32 / 128×64），无 LCD 屏",
    },
    "esp32c3_mini1": {
        "key": "esp32c3_mini1",
        "label": "ESP32-C3-MINI-1（虾哥 Mini C3）",
        "short": "ESP32-C3",
        "chip": "esp32c3",
        "flash_size": "4MB",
        "baud": 460800,
        "board_key": "BOARD_TYPE_XMINI_C3_V3",
        "screen_kind": "oled",
        "note": "4MB flash，OLED 小屏；烧录前务必确认芯片是 C3 而非 S3",
    },
    # av107 新增：AI 小智模块一代（1.54 寸方形彩屏成品模块）
    #   与上面两条 LCD 板型的区别：这是**另一块板**（星智 1.54 模块），
    #   分区表、按键布局、编进固件里的引脚都不同，固件**不能互刷**。
    #   实物按键：开关机键 / 音量+ / 音量− / BOOT 键（四个都是独立物理键）。
    "esp32s3_n16r8_xingzhi_154": {
        "key": "esp32s3_n16r8_xingzhi_154",
        "label": "ESP32-S3 N16R8（1.54 寸模块 · 成品机）",
        "short": "1.54 寸模块",
        "chip": "esp32s3",
        "flash_size": "16MB",
        "baud": 460800,
        "board_key": "BOARD_TYPE_XINGZHI_Cube_1_54TFT_WIFI",
        "screen_kind": "lcd",
        "note": "1.54 寸方形彩屏模块（AI 小智模块一代）；板上有开关机键、音量+/−、BOOT 键四个键",
    },
}

# ============================================================================
# 二、屏幕
# ============================================================================
# firmware_key 指向 FIRMWARE_FILES 里的键；None 表示当前没有对应固件（界面禁选并说明原因）
# resolution   像素（界面显示用）
# driver       驱动 IC（排障用）
# boards       ⚠️ 可选白名单：只允许这些板型选到本屏。**不写 = 所有同类板型都能选**。
#              为什么需要它（av107）：1.54 寸模块与面包板 LCD 板都有 240×240 的 ST7789 屏，
#              「同类屏」在 list_screens 里筛不出来 —— 但两者固件完全不同（板型/分区表都不同），
#              选错就是刷错板、开不了机。所以 LCD 这几款屏一律显式绑定板型。

SCREENS: dict[str, dict] = {
    # av114 新增：星知 Cube 2.0 成品机的屏。
    #   与下面「面包板板型」那条同为 240×320 ST7789、同尺寸，**但固件完全不同**，
    #   靠 boards 白名单把两者彻底隔开（这也是 av107 引入白名单的同一个理由）。
    "lcd_2_0_st7789_240x320_xingzhi": {
        "key": "lcd_2_0_st7789_240x320_xingzhi",
        "label": "2.0 寸 IPS 彩屏（星知 Cube 2.0 成品机 · 240×320）",
        "short": "2.0 寸",
        "kind": "lcd",
        "driver": "ST7789",
        "resolution": "240×320",
        "kconfig": "CONFIG_LCD_ST7789_240X320",
        "firmware_key": "cube_2_0",
        "boards": ["esp32s3_n16r8_xingzhi_cube_20"],
        "note": "星知 Cube 2.0 成品机专用（板型 xingzhi-cube-2.0）；与面包板板型固件不可互刷",
    },
    "lcd_2_0_st7789_240x320": {
        "key": "lcd_2_0_st7789_240x320",
        "label": "2.0 寸 IPS 彩屏（面包板板型 · 240×320）",
        "short": "2.0 寸",
        "kind": "lcd",
        "driver": "ST7789",
        "resolution": "240×320",
        "kconfig": "CONFIG_LCD_ST7789_240X320",
        "firmware_key": "lcd_2_0",
        "boards": ["esp32s3_n16r8_lcd"],
        "note": "面包板接线板型用的 2.0 寸屏；成品机请选上面那一项",
    },
    "lcd_1_8_st7735_128x160": {
        "key": "lcd_1_8_st7735_128x160",
        "label": "1.8 寸彩屏（128×160）",
        "short": "1.8 寸",
        "kind": "lcd",
        "driver": "ST7735",
        "resolution": "128×160",
        "kconfig": "CONFIG_LCD_ST7735_128X160",
        "firmware_key": None,
        "boards": ["esp32s3_n16r8_lcd"],
        "note": "固件暂未编译，需在服务器固件工程切换 Kconfig 后重新构建",
    },
    "lcd_1_3_st7789_240x240": {
        "key": "lcd_1_3_st7789_240x240",
        "label": "1.3 / 1.54 寸方屏（面包板板型 · 240×240）",
        "short": "1.3 / 1.54 寸",
        "kind": "lcd",
        "driver": "ST7789",
        "resolution": "240×240",
        "kconfig": "CONFIG_LCD_ST7789_240X240",
        "firmware_key": None,
        "boards": ["esp32s3_n16r8_lcd"],
        "note": "面包板板型用的方屏；成品 1.54 寸模块请选下面那一项",
    },
    # av107 新增：1.54 寸成品模块的屏（同尺寸不同板，固件独立）
    "lcd_1_54_st7789_240x240": {
        "key": "lcd_1_54_st7789_240x240",
        "label": "1.54 寸方屏（1.54 模块成品机 · 240×240）",
        "short": "1.54 寸模块",
        "kind": "lcd",
        "driver": "ST7789",
        "resolution": "240×240",
        "kconfig": "CONFIG_LCD_ST7789_240X240",
        "firmware_key": "lcd_1_54",
        "boards": ["esp32s3_n16r8_xingzhi_154"],
        "note": "AI 小智模块一代专用；板型 xingzhi-cube-1.54tft-wifi，与面包板板型固件不可互刷",
    },
    "oled_0_91_ssd1306_128x32": {
        "key": "oled_0_91_ssd1306_128x32",
        "label": "0.91 寸 OLED（128×32）",
        "short": "0.91 寸 OLED",
        "kind": "oled",
        "driver": "SSD1306",
        "resolution": "128×32",
        "kconfig": "CONFIG_OLED_SSD1306_128X32",
        "firmware_key": "oled_0_91",
        "note": "老款小屏，仅显示少量文字",
    },
    "oled_0_96_ssd1306_128x64": {
        "key": "oled_0_96_ssd1306_128x64",
        "label": "0.96 寸 OLED（128×64）",
        "short": "0.96 寸 OLED",
        "kind": "oled",
        "driver": "SSD1306",
        "resolution": "128×64",
        "kconfig": "CONFIG_OLED_SSD1306_128X64",
        "firmware_key": None,
        "note": "固件暂未编译，需在服务器固件工程切换 Kconfig 后重新构建",
    },
}

# ============================================================================
# 三、固件文件
# ============================================================================
# 说明：filename 是 ``app/firmware/`` 目录下的文件名；md5 用于打包与部署时校验完整性。
# 之所以写死 md5，是因为烧录包一旦固件被半截上传/损坏，客户烧进去就是砖，
# 必须在服务端先校验、客户端下载后再校验一次（flash.bat 里有校验步骤）。

FIRMWARE_DIR_NAME = "firmware"          # 相对 app/ 目录
FLASH_ADDR = "0x0"                      # merged bin 固定烧到 0x0
FLASH_MODE = "dio"                      # 与固件工程 CONFIG_ESPTOOLPY_FLASHMODE 一致
FLASH_FREQ = "80m"                      # 与固件工程 CONFIG_ESPTOOLPY_FLASHFREQ 一致

# 在线烧录（Web Serial + esptool-js）总开关。关掉后页面只保留「下载烧录包」，
# 在线烧录按钮标灰并提示。紧急情况下改这里 + 重启即可止血，无需改模板。
ONLINE_FLASH_ENABLED = True

# ---------------------------------------------------------------------------
# 页面可选的波特率（av101）
# ---------------------------------------------------------------------------
# 为什么要把波特率开放给客户选？—— 实测教训：
#   有些 USB 转串口板（尤其是廉价 CH340 克隆片）在 460800 下握手会一直失败，
#   表现是「进度条不动、日志停在正在连接芯片」；降到 115200 就一次过。
#   反过来，线材好、串口素质高的客户，用 921600 能把 9MB 固件的烧录时间砍掉一半。
# 所以给四档：默认档最稳，高档位留给愿意等的客户自己选。
#
# 说明：这一项只影响**写 flash 阶段**的速率。握手阶段无论选哪档都固定 115200
#       （esptool 的规矩：先低速握手认芯片，再用 changeBaud 提速）。
BAUD_CHOICES: list[dict] = [
    {"value": 115200, "label": "115200（最稳，慢）", "note": "任何线材都能过，9MB 约需 5-8 分钟"},
    {"value": 230400, "label": "230400（稳）", "note": "折中档"},
    {"value": 460800, "label": "460800（推荐）", "note": "默认档，多数 USB 转串口板都稳"},
    {"value": 921600, "label": "921600（最快）", "note": "仅线材好时用；失败会自动降回 460800 再试"},
]
DEFAULT_BAUD = 460800

# ---------------------------------------------------------------------------
# 握手看门狗超时（毫秒，av101）
# ---------------------------------------------------------------------------
# 参考站的实现在 esploader.main() 外面套了一层 20 秒的 Promise.race，
# 超过就抛「设备没有回应下载模式握手」。
# 我们之前没有这层 → 设备 USB-CDC 不响应时，页面会**无限期**停在
# 「正在连接芯片…」，客户既不知道出了什么事，也不知道该做什么。
# 20 秒是实测下来的合适值：正常握手 1-3 秒完成，超 20 秒基本可以判定没进下载模式。
HANDSHAKE_TIMEOUT_MS = 20000

# 连接芯片失败后的自动重连次数（含首次）。第 1 次失败后不再麻烦用户重选串口，
# 页面会自己用同一端口、降到 115200 再试 —— 参考站的做法，能救回一批
# 「高速率握手失败但低速能通」的现场。
HANDSHAKE_RETRY = 2

FIRMWARE_FILES: dict[str, dict] = {
    # av114 新增：星知 Cube 2.0 成品机（av99 = 四故障收敛版）
    #   ⚠️ 这是 **整片（v1part）形态**：9,575,120 字节，尾部补 0xFF 到 16MB，
    #      固定烧 **0x0**（分区表 + bootloader + app 全在里面）。
    #   ⚠️ 它与 FIRMWARE_DIR 里的 av99「纯 app」(3,013,696 B) 不是一回事：
    #      纯 app 要烧 0x100000，两者**不能搞混** —— 大小差 3 倍，一眼可辨。
    #   ⚠️ 与 lcd_2_0（面包板板型，md5 013c4357）**不可互刷**，见 BOARDS 注释。
    #   四故障修复内容（本版 = 修复后）：
    #     ① 开机没声音 → I2S 12 参数签名
    #     ②+③ 屏只显一半 / 花屏 / 镜像 → SpiLcdDisplay 构造宽高写反（应 240×320）
    #     ④ 音量键无效 → ADC 单通道电阻分压（非 GPIO 数字键）
    #   分区表 = partitions/v1/16m.csv（有 `model` 分区，本地唤醒词可用）。
    "cube_2_0": {
        "key": "cube_2_0",
        "filename": "fanyue_xingzhi_cube_2_0_pf771_v1part.bin",
        "display_name": "凡越 星知Cube 2.0 整片固件",
        "version": "pf771",
        "size": 16777216,
        "md5": "1fa9b03493282628196a3090f332152a",
        "note": '星知 Cube 2.0 成品机整片，烧 0x0；★pf771(2026-09-23) 修正功放使能脚 AUDIO_I2S_GPIO_PA：GPIO3 -> GPIO21（官方真值 AUDIO_CODEC_I2C_PA_EN=21）。此前 GPIO3 实为震动马达，配错导致功放永不使能、彻底无声。同时恢复 VIBRATING_MOTOR_PIN=GPIO3。已取代 pfkt。',
    },
    "lcd_2_0": {
        "key": "lcd_2_0",
        "filename": "fanyue_lcd_2_0_st7789_240x320.bin",
        "display_name": "凡越 2.0 寸 LCD 固件",
        "version": "av91e",
        "size": 9575120,
        "md5": "013c43570877c7162e213ccdb5d02139",
        "note": "含全屏时钟屏保、品牌字、气泡自动滚动",
    },
    "oled_0_91": {
        "key": "oled_0_91",
        "filename": "fanyue_oled_0_91_ssd1306_128x32.bin",
        "display_name": "凡越 0.91 寸 OLED 固件",
        "version": "av64j",
        "size": 8952071,
        "md5": "8fa2449631e23a947f44217d14d1f4db",
        "note": "老款小屏基础固件",
    },
    # av107 新增：1.54 寸模块（AI 小智模块一代）
    #   编译方式见 tools/_build_fw_154.py（服务器 docker + espressif/idf:v5.4.1）；
    #   板型 BOARD_TYPE_XINGZHI_Cube_1_54TFT_WIFI，分区表 partitions/v1/16m.csv。
    #   ⚠️ 三条必须保住的编译口径（错一条就是「刷进去不连凡越」或「唤醒词静默丢失」）：
    #     ① OTA_URL 指自建 OTA 服务域名（不是小智官方云 api.tenclass.net），需重编译固件
    #     ② 分区表用 v1（有 `model` 分区）—— esp_srmodel_init("model") 四处硬编码找这个分区名，
    #        换成 v2（8MB `assets`、无 `model`）会在运行时报错，但编译阶段**全绿不报警**
    #     ③ 板型选 1.54 那条，否则编出来的是 2.0 的屏参（黑屏）
    "lcd_1_54": {
        "key": "lcd_1_54",
        "filename": "fanyue_lcd_1_54_st7789_240x240.bin",
        "display_name": "凡越 1.54 寸模块固件",
        "version": "av107",
        "size": 3897952,
        "md5": "7cb3cf8f75777d209a8829cb1d08035c",
        "note": "1.54 寸模块专用（星智 1.54 板型），含凡越服务器地址与免唤醒",
    },
}


# ============================================================================
# 四、查询接口（供 admin / client 路由调用）
# ============================================================================


def list_boards() -> list[dict]:
    """返回全部开发板型号，按界面展示顺序排列。"""
    order = ["esp32s3_n16r8_xingzhi_cube_20", "esp32s3_n16r8_lcd",
             "esp32s3_n16r8_xingzhi_154", "esp32s3_n16r8_oled", "esp32c3_mini1"]
    return [BOARDS[k] for k in order if k in BOARDS]


def list_screens(board_key: str | None = None) -> list[dict]:
    """返回屏幕列表；传 board_key 时只返回该板型能用的屏幕。

    两道筛选：
      1) ``kind``（lcd / oled）与板型 ``screen_kind`` 一致 —— 例如 OLED 板型不能选 LCD 屏；
      2) 屏幕若写了 ``boards`` 白名单，则只有名单内的板型能选到它。

    第 2 道是 av107 补的：光看大类筛不出「同为 240×240 ST7789、但板型不同」的两块屏，
    而两者的固件完全不能互刷 —— 一旦让客户选到，就是刷错板开不了机。
    """
    if not board_key:
        return list(SCREENS.values())
    board = BOARDS.get(board_key)
    if not board:
        return list(SCREENS.values())
    want = board.get("screen_kind")
    out = []
    for s in SCREENS.values():
        if s.get("kind") != want:
            continue
        allow = s.get("boards")
        if allow and board_key not in allow:
            continue
        out.append(s)
    return out


def _ready_labels() -> str:
    """列出「已编译好、可直接烧录」的屏幕显示名（用于错误提示里给用户指路）。

    刻意不写死在文案里 —— av107 之前那句是硬编码的「2.0 寸 LCD、0.91 寸 OLED」，
    新增 1.54 模块后就会变成误导（说了没有的、少了真有的）。
    """
    names = [s["label"] for s in SCREENS.values() if s.get("firmware_key")]
    return "、".join(names) if names else "暂无"


def resolve(board_key: str, screen_key: str) -> dict:
    """把（开发板型号, 屏幕）解析成一份可直接烧录的完整参数。

    返回 dict，一定包含 ``ok`` 字段：
        ok=True  → 另含 board / screen / firmware / esptool 参数
        ok=False → 另含 ``error``（给用户看的中文原因）

    这是本模块的主入口，页面与打包服务都走它，避免各处重复拼参数。
    """
    board = BOARDS.get(board_key)
    if not board:
        return {"ok": False, "error": f"未知的开发板型号：{board_key}"}

    screen = SCREENS.get(screen_key)
    if not screen:
        return {"ok": False, "error": f"未知的屏幕型号：{screen_key}"}

    # 板型与屏幕大类必须匹配（LCD 板配 LCD 屏）
    if screen.get("kind") != board.get("screen_kind"):
        return {
            "ok": False,
            "error": (
                f"「{board['label']}」不支持「{screen['label']}」，"
                f"请选择与板型匹配的屏幕"
            ),
        }

    # ⚠️ 同大类还不够：页面虽然按白名单过滤了，但 board/screen 是**请求参数**，
    #    改了就能绕过前端。这里再挡一道，否则会把另一块板的固件烧进客户设备。
    allow = screen.get("boards")
    if allow and board_key not in allow:
        return {
            "ok": False,
            "error": (
                f"「{screen['label']}」不是「{board['label']}」用的屏，"
                f"固件不能互刷。请先确认设备型号再选屏幕"
            ),
        }

    fw_key = screen.get("firmware_key")
    if not fw_key:
        ready = _ready_labels()
        return {
            "ok": False,
            "error": (
                f"「{screen['label']}」的固件暂未编译，无法生成烧录包。"
                f"目前可直接烧录的是：{ready}"
            ),
        }

    firmware = FIRMWARE_FILES.get(fw_key)
    if not firmware:
        return {"ok": False, "error": f"固件清单缺失：{fw_key}"}

    return {
        "ok": True,
        "board": board,
        "screen": screen,
        "firmware": firmware,
        "esptool": {
            "chip": board["chip"],
            "baud": board["baud"],
            "flash_size": board["flash_size"],
            "flash_mode": FLASH_MODE,
            "flash_freq": FLASH_FREQ,
            "flash_addr": FLASH_ADDR,
        },
    }


def describe_machine(chip: str | None, hardware_model: str | None,
                     firmware_version: str | None) -> dict:
    """把设备上报的芯片/板型整理成「本机信息」展示文案。

    数据来自设备 OTA 上报（``chip_model_name`` → Device.hardware_model）与
    最近一次心跳的固件版本号。整机没上报过就返回未识别，由前端提示「插上设备并上电」。
    """
    chip = (chip or "").strip().lower()
    hardware_model = (hardware_model or "").strip()

    chip_label = {
        "esp32s3": "ESP32-S3",
        "esp32c3": "ESP32-C3",
        "esp32s2": "ESP32-S2",
        "esp32": "ESP32",
    }.get(chip, chip.upper() if chip else "")

    # 由固件工程里的板型标识推断屏幕大类
    # ⚠️ 顺序有讲究：1.54 模块的板型串是 `xingzhi-cube-1.54tft-wifi`，
    #    里面没有 `lcd`（写的是 tft），所以必须先按尺寸关键词判，再走大类兜底。
    #    av114 同理：星知 Cube 2.0 的串是 `xingzhi-cube-2.0-wifi`，也没写 lcd。
    hm = hardware_model.lower()
    screen_label = ""
    if "xingzhi-cube-2" in hm:
        screen_label = "2.0 寸彩屏（星知 Cube 2.0 成品机）"
    elif "1.54" in hm or "1-54" in hm:
        screen_label = "1.54 寸方屏模块"
    elif "lcd" in hm:
        screen_label = "LCD 彩屏"
    elif "bread-compact-wifi" in hm:
        screen_label = "OLED 小屏"

    parts = [p for p in (chip_label, screen_label) if p]
    rec = {
        "chip": chip,
        "chip_label": chip_label,
        "hardware_model": hardware_model,
        "firmware_version": (firmware_version or "").strip(),
        "summary": " / ".join(parts) if parts else "未识别",
        "recognized": bool(parts),
    }
    rec.update(screen_detail(hardware_model))
    rec.update(suggest_config(chip, hardware_model))
    return rec


def _kernel_fw_version(hardware_model: str) -> str:
    """从硬件上报串里取一个可比较的固件标识（用于版本比较）。

    设备 OTA 上报的 ``hardware_model`` 形如 ``bread-compact-wifi-lcd``，
    仅凭它无法拿到 av 版本号，所以这里只做归一化，真正的版本号仍来自
    ``Device.firmware_version``。
    """
    return (hardware_model or "").strip().lower()


def screen_detail(hardware_model: str | None) -> dict:
    """从上报的板型串解析出「屏幕描述」与匹配的屏幕型号。

    ESP32 侧只上报板型名（如 ``bread-compact-wifi-lcd`` / ``esp32-s3``），
    屏幕尺寸未必带在内。因此这里做两件事：

    1. 若字符串里带了分辨率关键字（``240x320`` / ``st7789`` 等）→ 精确匹配到某款屏幕；
    2. 否则按大类给出笼统描述（``LCD 彩屏`` / ``OLED 小屏``），
       并给出该大类下的**默认屏幕**作为建议值，让操作人少一次下拉选择。

    返回 ``screen_desc``（展示文案）、``screen_key``（精确匹配到的屏幕 key，可能为 None）、
    ``screen_size``（如 ``2.0 寸``）、``screen_kind``（lcd / oled）。
    """
    raw = (hardware_model or "").strip().lower()
    # ⚠️ `.` 也要归一化（av114）：星知 Cube 2.0 的板型串是 `xingzhi-cube-2.0-wifi`，
    #    带点号；不处理的话 `xingzhi-cube-2` 这类子串匹配会因点号而被绕过。
    norm = (raw.replace(" ", "").replace("_", "-").replace("*", "x")
            .replace("×", "x").replace(".", "-"))

    out = {"screen_desc": "", "screen_key": None, "screen_size": "", "screen_kind": ""}
    if not raw:
        return out

    # ① 先按板型串里的尺寸关键词精确匹配（av107）
    #    为什么这步要在驱动/分辨率之前：模块系列上报的是板型名
    #    （`xingzhi-cube-1.54tft-wifi`），里面既没有 `st7789` 也没有 `240x240`，
    #    只靠下面那两轮永远匹配不到具体屏幕，只能退化成大类 —— 操作人就得自己选，容易选错。
    if "1.54" in norm or "1-54" in norm:
        s = SCREENS.get("lcd_1_54_st7789_240x240")
        if s:
            out["screen_key"] = s["key"]
            out["screen_desc"] = s["label"]
            out["screen_size"] = s.get("short", "")
            out["screen_kind"] = s.get("kind", "")
            return out

    # av114：星知 Cube 2.0 成品机（板型串 xingzhi-cube-2.0-wifi → 归一化成 xingzhi-cube-2-0-wifi）
    #    必须排在「1.54」判定之后、驱动/分辨率匹配之前：
    #    这个串里既没有 `st7789` 也没有 `240x320`，落到后面那两轮永远匹配不到，
    #    会退化成大类描述 → 操作人得自己手选，而 2.0 寸有两款屏（面包板 / 成品机），必选错。
    if "xingzhi-cube-2-0" in norm or "xingzhi-cube-2" in norm:
        s = SCREENS.get("lcd_2_0_st7789_240x320_xingzhi")
        if s:
            out["screen_key"] = s["key"]
            out["screen_desc"] = s["label"]
            out["screen_size"] = s.get("short", "")
            out["screen_kind"] = s.get("kind", "")
            return out

    # 先按驱动或分辨率精确匹配
    for s in SCREENS.values():
        driver = (s.get("driver") or "").lower()
        res = (s.get("resolution") or "").lower().replace("×", "x")
        if driver and driver in norm:
            out["screen_key"] = s["key"]
            out["screen_desc"] = s["label"]
            out["screen_size"] = s.get("short", "")
            out["screen_kind"] = s.get("kind", "")
            return out
        if res and res in norm:
            out["screen_key"] = s["key"]
            out["screen_desc"] = s["label"]
            out["screen_size"] = s.get("short", "")
            out["screen_kind"] = s.get("kind", "")
            return out

    # 退化为大类描述
    if "lcd" in norm:
        out["screen_kind"] = "lcd"
        out["screen_desc"] = "LCD 彩屏（尺寸以实物为准）"
    elif "oled" in norm or "bread-compact-wifi" in norm or "c3" in norm:
        out["screen_kind"] = "oled"
        out["screen_desc"] = "OLED 小屏（尺寸以实物为准）"
    return out


def suggest_config(chip: str | None, hardware_model: str | None) -> dict:
    """根据设备上报信息，推荐要选的（开发板型号, 屏幕）。

    目的：让操作人打开页面就能看到「建议配置」，减少选错。
    匹配不到时返回空字符串，前端显示 ``—``。
    """
    chip = (chip or "").strip().lower()
    norm = (hardware_model or "").strip().lower()
    board_key = ""

    if chip == "esp32c3":
        board_key = "esp32c3_mini1"
    elif chip == "esp32s3":
        # ⚠️ 顺序逐个变敏感，两条都必须排在 lcd/oled 兜底之前，且 1.54 必须在 2.0 之前判
        #    （1.54 的串 `xingzhi-cube-1.54tft-wifi` 里没有 lcd，落到后面会被兜底成面包板板型）：
        #    ① 星知 Cube 2.0 成品机：串 `xingzhi-cube-2.0-wifi`，不含 lcd/oled
        #    ② 1.54 模块：串 `xingzhi-cube-1.54tft-wifi`，不含 lcd/oled
        #    判错的后果是推荐到**另一块板的固件** → 刷进去黑屏，所以这里宁细勿粗。
        if "xingzhi-cube-2" in norm:
            board_key = "esp32s3_n16r8_xingzhi_cube_20"
        elif "1.54" in norm or "1-54" in norm:
            board_key = "esp32s3_n16r8_xingzhi_154"
        elif "lcd" in norm:
            board_key = "esp32s3_n16r8_lcd"
        elif "bread-compact-wifi" in norm or "oled" in norm:
            board_key = "esp32s3_n16r8_oled"
        else:
            board_key = "esp32s3_n16r8_lcd"   # 现网主力机型兜底

    board = BOARDS.get(board_key) or {}
    # 屏幕：优先精确匹配；匹配到的屏必须**确实属于这块板**（白名单），否则退回该板第一款
    detail = screen_detail(hardware_model)
    allowed = [s["key"] for s in list_screens(board_key)] if board else []
    screen_key = detail.get("screen_key")
    if screen_key and allowed and screen_key not in allowed:
        screen_key = None
    if not screen_key and allowed:
        screen_key = allowed[0]

    return {
        "suggest_board": board.get("label", ""),
        "suggest_board_key": board_key,
        "suggest_screen": SCREENS.get(screen_key, {}).get("label", "") if screen_key else "",
        "suggest_screen_key": screen_key or "",
    }


def baud_choices() -> list[dict]:
    """返回页面可选的波特率档位（av101）。"""
    return [dict(b) for b in BAUD_CHOICES]


def resolve_baud(value) -> int:
    """把前端传来的波特率归一化成合法值。

    前端可能传字符串（``"460800"``）、空值、或被改过的非法值。
    一律回落到 ``DEFAULT_BAUD``，**绝不把非法值透传给芯片**。
    """
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_BAUD
    for b in BAUD_CHOICES:
        if b["value"] == v:
            return v
    return DEFAULT_BAUD


def page_payload() -> dict:
    """页面渲染所需的全量元数据（admin 与 client 共用，避免各拼一遍）。

    返回的 ``boards`` / ``screens`` 已附带 ``has_firmware`` 标记，
    前端据此把「暂无固件」的屏幕标出来，避免用户选了才报错。
    """
    boards = []
    for b in list_boards():
        item = dict(b)
        item["screens"] = [s["key"] for s in list_screens(b["key"])]
        item["has_firmware"] = any(
            s.get("firmware_key") for s in list_screens(b["key"])
        )
        boards.append(item)

    screens = []
    for s in SCREENS.values():
        item = dict(s)
        item["has_firmware"] = bool(s.get("firmware_key"))
        screens.append(item)

    total = len(SCREENS)
    ready = sum(1 for s in SCREENS.values() if s.get("firmware_key"))
    combos = sum(
        1 for b in BOARDS.values()
        for s in SCREENS.values()
        if s.get("kind") == b.get("screen_kind") and s.get("firmware_key")
    )
    return {
        "boards": boards,
        "screens": screens,
        # av101：在线烧录的可调参数（波特率档位、看门狗超时、重试次数）
        "bauds": baud_choices(),
        "default_baud": DEFAULT_BAUD,
        "handshake_timeout_ms": HANDSHAKE_TIMEOUT_MS,
        "handshake_retry": HANDSHAKE_RETRY,
        "stats": {
            "boards": len(BOARDS),
            "screens": total,
            "screens_ready": ready,
            "screens_missing": total - ready,
            "firmware_ready": len(FIRMWARE_FILES),
            "combos": combos,
        },
    }


def stats() -> dict:
    """给页面顶部统计卡片用的汇总数字。"""
    return page_payload()["stats"]


def find_by_mac(db, mac: str):
    """按 MAC 在数据库里找设备（admin 溯源用）。

    单独抽出来是因为 MAC 大小写/分隔符不统一（``e8:f6:0a:...`` / ``E8-F6-0A-...``），
    这里统一归一化后比对，避免查不到。
    """
    from app.models import Device  # 延迟导入，避免服务层反向依赖模型层

    want = _norm_mac(mac)
    if not want:
        return None
    for dev in db.query(Device).all():
        if _norm_mac(dev.mac) == want:
            return dev
    return None


def _norm_mac(mac: str | None) -> str:
    """MAC 归一化：去掉所有分隔符并转小写。"""
    if not mac:
        return ""
    return "".join(ch for ch in str(mac).lower() if ch in "0123456789abcdef")
