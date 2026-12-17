# -*- coding: utf-8 -*-
"""从输入中提取抖音直播间 ID，供 start.bat 调用。

用法：python extract_live.py "https://live.douyin.com/72021855171?anchor_id=..."
输出：72021855171（识别失败输出空行）

规则：
  1. 优先匹配 live.douyin.com/<数字> （直播间标准 URL）
  2. 否则取第一段 6 位以上纯数字（容错：粘贴了纯 ID 或其它格式）
"""
import re
import sys

u = sys.argv[1] if len(sys.argv) > 1 else ""

m = re.search(r"live\.douyin\.com/(\d{6,})", u)
if not m:
    m = re.search(r"(\d{6,})", u)

print(m.group(1) if m else "")
