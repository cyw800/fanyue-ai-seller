"""商品库商品应用到设备（2026-09-06 av78 开播台「选品开播」）

背景：客户在开播台勾选 N 个商品库商品作为「本场上架商品」后点启动导播。
商品库(Product)每个商品 = 一份完整配置（persona_prompt + direct_plan_json +
llm + voice + sales_mode 等全套），但一台设备同时只有一份生效的 SpeechConfig
（覆盖式，director 定时逼单/防冷场读它）。av78 前弹幕回复链路会把该客户
script_item 里**所有**启用话术整库注入 system prompt，导致讲 A 商品讲到一半
串到历史残留的 B 商品。

本服务把选中的商品库商品「整套应用到设备」：
  ① 首个选中商品的整套配置写 device 的 SpeechConfig + device 音色/大模型/销售模式
     —— 导播「定时逼单/防冷场」主配置听首个商品；
  ② 对**每个**选中商品，从其 direct_plan_json 经 _scripts_from_direct_plan 提炼
     代表性话术，重建该 product_name 的 script_item（删旧插新，覆盖旧版使其与
     商品库最新版一致）—— 弹幕回复/轮播只在本场上架商品集内取话术；
  ③ 设 dev.live_product_ids = 选中商品库 id 有序集、dev.carousel_product_ids =
     选中商品 product_name 有序集、dev.carousel_index = 0 —— 多选中时弹幕回复
     在本场商品间转，冷场轮播按 product_name 轮转。

绝不触碰商品库内容（商品库仍只读快照，本服务只往 device / speech_config /
script_item 写，方向与「保存到商品库」正好相反、互不破坏）。
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from sqlalchemy.orm import Session

from app.models import Device, Product, ScriptItem, SpeechConfig
from app.services.speech_config_gen import _scripts_from_direct_plan
from app.services.speech_config_plan import decode_plan

logger = logging.getLogger("app_to_device")


def _parse_links(product_links_json: Optional[str]) -> list[dict]:
    """解析 Product.product_links_json → list[dict]（安全降级）"""
    try:
        arr = json.loads(product_links_json or "[]")
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


def _ensure_speech_config(db: Session, dev: Device, customer_id: int) -> SpeechConfig:
    """取设备的 SpeechConfig；不存在则按默认新建（一台设备一份）"""
    cfg = db.query(SpeechConfig).filter_by(device_id=dev.id).first()
    if cfg:
        return cfg
    cfg = SpeechConfig(customer_id=customer_id, device_id=dev.id, status="done")
    db.add(cfg)
    db.flush()
    return cfg


def _plan_text_for_product(p: Product) -> Optional[str]:
    """返回完整可执行的 plan JSON 字符串（缺键用默认补齐，避免 director 读到残缺 plan）"""
    plan = decode_plan(p.direct_plan_json)  # 非法/空 → 默认方案 dict
    return json.dumps(plan, ensure_ascii=False)


def apply_products_to_device(
    db: Session,
    dev: Device,
    products: list[Product],
    customer_id: int,
) -> dict:
    """把有序的商品列表「整套应用到设备」。返回摘要 dict 供审计/日志。

    products 必须都已校验归属该客户且非空。products[0] = 本场主配置。
    """
    if not products:
        return {"ok": False, "applied": 0, "primary": None}

    primary = products[0]
    cfg = _ensure_speech_config(db, dev, customer_id)

    # ---- ① 首个商品整套覆盖 SpeechConfig（director 定时主配置）----
    cfg.sales_mode = primary.sales_mode or "retail"
    cfg.role_name = primary.role_name
    cfg.selling_points = primary.selling_points
    cfg.product_links_json = primary.product_links_json
    cfg.after_sales = primary.after_sales or "seven_return_freight"
    cfg.custom_after_sales = primary.custom_after_sales
    cfg.store_address = primary.store_address
    cfg.business_hours = primary.business_hours
    cfg.local_packages_json = primary.local_packages_json
    cfg.local_service_type = primary.local_service_type
    cfg.tone = primary.tone or "passionate"
    cfg.persona_prompt = primary.persona_prompt
    cfg.direct_plan_json = _plan_text_for_product(primary)
    cfg.voice_id = primary.voice_id or primary.tts_voice
    cfg.status = "done"
    cfg.last_error = None
    cfg.gen_notice = None

    # ---- 同步 device 字段（销售模式/音色/大模型，与 speech_config_gen 写设备一致）----
    dev.sales_mode = primary.sales_mode or "retail"
    dev.tts_voice = primary.tts_voice or primary.voice_id
    if primary.llm_provider_id is not None:
        dev.llm_provider_id = primary.llm_provider_id
        dev.llm_model = primary.llm_model
    db.flush()

    # ---- ② 每个选中商品从最新 plan 重建其 script_item（删旧插新）----
    inserted_total = 0
    for p in products:
        plan = decode_plan(p.direct_plan_json)
        scripts = _scripts_from_direct_plan(plan, role_name=p.role_name)
        # product_name 取商品库自身命名（来源 product_links[0].name，稳定关联）
        product_name = (p.product_name or "").strip()
        if not product_name:
            continue
        # 删旧（覆盖旧版，使 script_item 与本商品库最新版一致）
        db.query(ScriptItem).filter_by(
            customer_id=customer_id, product_name=product_name
        ).delete(synchronize_session=False)
        db.flush()
        inserted = 0
        for i, s in enumerate(scripts):
            if not isinstance(s, dict):
                continue
            title = (s.get("title") or "").strip()[:64]
            content = (s.get("content") or "").strip()[:1000]
            if not title or not content:
                continue
            _tp = (s.get("type") or "fixed").strip()
            if _tp not in ("fixed", "generated"):
                _tp = "fixed"
            db.add(ScriptItem(
                customer_id=customer_id,
                product_name=product_name,
                title=title,
                content=content,
                type=_tp,
                enabled=True,
                sort_order=i,
            ))
            inserted += 1
        inserted_total += inserted
        logger.info(
            "[app_to_device] rebuild scripts product=%r device=%s n=%d",
            product_name, dev.id, inserted,
        )
    db.flush()

    # ---- ③ 记录本场上架商品集（live_product_ids）+ 轮播集 + 轮播游标归零 ----
    live_ids = [str(p.id) for p in products]
    carousel_names = [p.product_name for p in products if p.product_name]
    dev.live_product_ids = ",".join(live_ids)
    dev.carousel_product_ids = ",".join(carousel_names)
    dev.carousel_index = 0

    return {
        "ok": True,
        "applied": len(products),
        "primary": primary.product_name,
        "script_items": inserted_total,
    }
