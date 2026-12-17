# 固件目录（app/firmware/）

设备烧录用的固件 `*.bin` 放在本目录，**不随代码仓库分发**（体积大，`.gitignore` 已忽略 `*.bin`）。
本文件是占位说明，保证目录存在、部署时路径可解析。

## 规则

- 代码通过 `app/services/flash_package.py` 的 `firmware_dir()` 定位本目录，
  即运行时路径为 `<项目根>/app/firmware/`。
- 期望的文件名、字节数、md5 由 `app/services/firmware_catalog.py` 的 `FIRMWARE_FILES` 写死，
  例如：

  | 固件键 | 文件名 | 字节数 |
  |---|---|---|
  | `cube_2_0` | `fanyue_xingzhi_cube_2_0_pf771_v1part.bin` | 16,777,216 |
  | `lcd_2_0` | `fanyue_lcd_2_0_st7789_240x320.bin` | 9,575,120 |
  | `oled_0_91` | `fanyue_oled_0_91_ssd1306_128x32.bin` | 8,952,071 |
  | `lcd_1_54` | `fanyue_lcd_1_54_st7789_240x240.bin` | 3,897,952 |

  以 `firmware_catalog.py` 中的实际清单为准。

## 缺固件时的表现

- 客户「固件烧录」页对应板型显示“暂无固件”，在线烧录按钮不可用；
- `GET /client/firmware/check` 会逐个报缺失 / 大小不符 / md5 不符。

## 放入固件后自检

```bash
python - <<'PY'
from pathlib import Path
from app.services import firmware_catalog as c
from app.services.flash_package import file_md5
d = Path("app/firmware")
for k, m in c.FIRMWARE_FILES.items():
    p = d / m["filename"]
    if not p.is_file():
        print(f"[缺] {k:8s} {m['filename']}")
        continue
    ok_size = p.stat().st_size == m["size"]
    ok_md5 = file_md5(p) == m["md5"]
    print(f"[{'OK' if ok_size and ok_md5 else '不匹配'}] {k:8s} size={p.stat().st_size} md5={'ok' if ok_md5 else 'bad'}")
PY
```

## wheels 子目录（可选）

`app/firmware/wheels/` 供烧录包内附带 Python 依赖轮子使用，缺省时可不存在。