"""本场上架商品集（2026-09-06 av78，barrage/director/carousel 共用）

背景：一台设备同一时刻只"卖"它本场上架的商品。弹幕回复/冷场轮播/导播都只能
在这些商品的脚本间取话术讲，绝不能把客户 script_item 里**所有历史残留商品**
的启用话术整库注入（av78 根因：讲金骏眉红茶讲到一半串到旧款「拉线绘画机器人」）。

本场上架商品集的来源（两选一，优先级从上到下）：
  ① dev.live_product_ids（product_lib.id 逗号分隔，开播台选品写入，见
     app/services/app_to_device.apply_products_to_device）→ 对应商品 product_name 有序集；
  ② 未选（live_product_ids 空）→ 回落设备当前 SpeechConfig.product_links_json
     首个商品名（单元素，保证默认仍只讲设备当前配置的商品，绝不整库注入）。

任一来源都解析不到具体商品名时返回 []（上游据此**不注入任何 script**，
宁可少讲也不串品）。carousel 轮播已由 apply_products_to_device 把 product_name
同步到 dev.carousel_product_ids，天然在本场集内轮转，无需额外改动。
"""
from __future__ import annotations

import json
import logging
from typing import Optional, Sequence

from sqlalchemy.orm import Session

from app.models import Device, Product, SpeechConfig

logger = logging.getLogger("live_product_set")


def _ids_from_raw(raw: Optional[str]) -> list[int]:
    if not raw:
        return []
    out = []
    for part in raw.split(","):
        part = (part or "").strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            continue
    return out


def _first_product_name_of_speech_config(db: Session, dev: Device) -> Optional[str]:
    """设备当前 SpeechConfig 产品链接第一项 name（未选品时的默认单商品）"""
    cfg = db.query(SpeechConfig).filter_by(device_id=dev.id).first()
    if not cfg or not cfg.product_links_json:
        return None
    try:
        pl = json.loads(cfg.product_links_json or "[]")
    except Exception:
        return None
    if pl and isinstance(pl, list):
        name = (pl[0].get("name") or "").strip() if isinstance(pl[0], dict) else ""
        if name:
            return name[:128]
    return None


def resolve_live_product_names(db: Session, dev: Device) -> list[str]:
    """解析设备本场上架商品的 product_name 有序集（见模块 docstring）。"""
    if dev is None:
        return []
    dev_id = getattr(dev, "id", None)
    customer_id = getattr(dev, "customer_id", None)

    # ① live_product_ids 显式指定 → 商品库商品
    ids = _ids_from_raw(getattr(dev, "live_product_ids", None))
    if ids:
        rows = (
            db.query(Product)
            .filter(Product.customer_id == customer_id)
            .filter(Product.id.in_(ids))
            .all()
        )
        by_id = {p.id: p for p in rows}
        # 按 live_product_ids 原顺序输出（id 顺序即客户勾选顺序）
        names: list[str] = []
        for pid in ids:
            p = by_id.get(pid)
            if p and (p.product_name or "").strip():
                names.append(p.product_name.strip())
        if names:
            return names[:50]
        # 商品 id 都在库里但全无 name（异常）→ 不返回，走默认回落，避免空集误判
        return []

    # ② 未选 → 回落设备当前 SpeechConfig 单商品
    try:
        name = _first_product_name_of_speech_config(db, dev)
    except Exception:
        name = None
    if name:
        return [name]
    return []


def live_script_products(db: Session, dev: Device) -> list[str]:
    """给 script_item 注入查询用：本场上架商品集的 product_name（兼容无 dev/无商品）。"""
    try:
        return resolve_live_product_names(db, dev)
    except Exception as e:  # 极端异常不阻塞弹幕回复主流程
        logger.warning("[live_product_set] resolve failed: %s", e)
        return []
