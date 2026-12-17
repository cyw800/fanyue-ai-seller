"""FastAPI 入口"""
import sys
import asyncio
import logging
from pathlib import Path
from datetime import timedelta
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from loguru import logger

from app.config import settings, BASE_DIR
from app.db import init_db, SessionLocal
from app.models import Admin, ModelPricing
from app.auth import hash_password
from app.routers import admin as admin_router
from app.routers import client as client_router
from app.routers import device as device_router
from app.routers import xiaozhi_compat as xiaozhi_compat_router
from app.routers import agent as agent_router


# ---------- std logging -> loguru 桥接 ----------
# xiaozhi_compat.py 等模块用 std logging，不桥接的话 docker logs 里看不到（观测黑洞）
class _LoguruHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = logging.currentframe(), 2
        while frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(
            level, record.getMessage())


logging.basicConfig(handlers=[_LoguruHandler()], level=logging.INFO, force=True)


def _make_agent_code(seed: str = "") -> str:
    """生成代理路径前缀 slug（用于客户登录地址 /a/<agent_code>/client/login）。

    只保留小写字母数字，取 8 位；不够则用随机字符补足。同表内唯一性由调用方核对。
    """
    import re as _re
    import secrets as _secrets
    base = _re.sub(r"[^a-z0-9]", "", (seed or "").lower())
    if len(base) < 8:
        base = (base + _secrets.token_hex(6))
    return base[:8]


def _unique_agent_code(db, seed: str = "", exclude_id: int | None = None) -> str:
    """生成不与 admin 表已存在 agent_code 冲突的 slug"""
    from sqlalchemy import text as _text
    for _ in range(20):
        code = _make_agent_code(seed)
        rows = db.execute(
            _text("SELECT id FROM admin WHERE agent_code=:c"), {"c": code}).fetchall()
        if not any(r[0] != exclude_id for r in rows):
            return code
        seed = ""  # 第一轮撞了，后面走纯随机
    return _make_agent_code("")


# ---------- lifespan：建表 + 初始化 ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"[boot] {settings.app_name} v{settings.app_version}")
    logger.info(f"[boot] db: {settings.database_url}")

    # 1) 建表
    init_db()

    # 1.1) 兼容老库：给已存在的 device 表加 activation_code / tts_voice 列（幂等）
    with SessionLocal() as db:
        from sqlalchemy import text
        cols = [row[1] for row in db.execute(text("PRAGMA table_info(device)")).fetchall()]
        if "activation_code" not in cols:
            db.execute(text("ALTER TABLE device ADD COLUMN activation_code VARCHAR(6)"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_device_activation_code ON device(activation_code)"))
            db.commit()
            logger.info("[boot] ALTER device ADD activation_code (legacy db upgrade)")
        else:
            logger.info("[boot] device.activation_code already exists, skip ALTER")
        if "tts_voice" not in cols:
            db.execute(text("ALTER TABLE device ADD COLUMN tts_voice VARCHAR(128)"))
            db.commit()
            logger.info("[boot] ALTER device ADD tts_voice (legacy db upgrade)")
        else:
            logger.info("[boot] device.tts_voice already exists, skip ALTER")
        # remark 留给业务自用；本系统不再追加 OTA 痕迹（OTA 事件改记 activation_log）

        # ---- 抖音直播助手字段（2026-08-27 新增）----
        live_cols_to_add = [
            ("live_url", "VARCHAR(256)"),
            ("live_room_id", "VARCHAR(32)"),
            ("live_mode", "VARCHAR(16) DEFAULT 'off'"),
            ("live_barrage_token", "VARCHAR(64)"),
            ("live_started_at", "DATETIME"),
            ("live_last_msg_at", "DATETIME"),
            ("live_priority", "VARCHAR(16) DEFAULT 'barrage'"),
            # ---- 2026-09-03 卖货机式暂停软开关（stage A）----
            ("live_paused", "BOOLEAN DEFAULT 0"),
            ("ai_role", "VARCHAR(32) DEFAULT '默认助手'"),
            # ---- 2026-08-29 卖货三步配置（音色设置.txt）----
            ("role_prompt_mode", "VARCHAR(16) DEFAULT 'preset'"),
            ("custom_prompt", "TEXT"),
            ("carousel_product_ids", "VARCHAR(512)"),
            ("carousel_interval", "INTEGER DEFAULT 60"),
            ("carousel_index", "INTEGER DEFAULT 0"),
            ("carousel_mode", "VARCHAR(16) DEFAULT 'cold'"),
            # ---- 2026-09-03 开播台 console：防冷场开关 ----
            ("anti_cold_enabled", "BOOLEAN DEFAULT 1"),
            # ---- 2026-09-04 开播台 console：人工唤醒开关（屏蔽外界现场声应答）----
            ("manual_wake", "BOOLEAN DEFAULT 0"),
            # ---- 2026-09-01 直播间管理：设备关联直播间（live_room.id）----
            ("room_ref_id", "INTEGER"),
            # ---- 2026-09-01 销售模式模板（功能⑥）----
            ("sales_mode", "VARCHAR(16) DEFAULT 'retail'"),
            # ---- 2026-09-06 av78 开播台本场上架商品（product_lib.id 逗号分隔）----
            ("live_product_ids", "VARCHAR(512)"),
        ]
        for col_name, col_type in live_cols_to_add:
            if col_name not in cols:
                db.execute(text(f"ALTER TABLE device ADD COLUMN {col_name} {col_type}"))
                db.commit()
                logger.info(f"[boot] ALTER device ADD {col_name} ({col_type})")
            else:
                logger.info(f"[boot] device.{col_name} already exists, skip ALTER")
        # 给新加的索引补上（IF NOT EXISTS 防重复）
        db.execute(text("CREATE INDEX IF NOT EXISTS ix_device_live_room_id ON device(live_room_id)"))
        db.execute(text("CREATE INDEX IF NOT EXISTS ix_device_live_mode ON device(live_mode)"))
        db.execute(text("CREATE INDEX IF NOT EXISTS ix_device_live_barrage_token ON device(live_barrage_token)"))
        db.execute(text("CREATE INDEX IF NOT EXISTS ix_device_room_ref_id ON device(room_ref_id)"))
        db.commit()

        # ---- 2026-09-07 AI 角色页下线：删除 persona_id / rule_ids 死列（幂等 DROP）----
        # 老库 SQLite <3.35 不支持 DROP COLUMN 时静默跳过（死列无害，无人再读写）；
        # SQLite 3.35+ 正常删除。注意 DROP 前不得有任何引用它们的索引/触发器。
        cols = [row[1] for row in db.execute(text("PRAGMA table_info(device)")).fetchall()]
        for drop_col in ("persona_id", "rule_ids"):
            if drop_col in cols:
                try:
                    db.execute(text(f"ALTER TABLE device DROP COLUMN {drop_col}"))
                    db.commit()
                    logger.info(f"[boot] ALTER device DROP COLUMN {drop_col}")
                except Exception as _e:
                    db.rollback()
                    logger.warning(f"[boot] device DROP COLUMN {drop_col} unsupported/skipped: {_e}")

        # ---- 2026-08-30 客户自选 LLM/STT/TTS 模型（设备 5 字段）----
        model_select_cols = [
            ("llm_provider_id", "INTEGER"),
            ("llm_model", "VARCHAR(128)"),
            ("stt_provider_id", "INTEGER"),
            ("stt_model", "VARCHAR(128)"),
            ("tts_provider_id", "INTEGER"),
        ]
        for col_name, col_type in model_select_cols:
            if col_name not in cols:
                db.execute(text(f"ALTER TABLE device ADD COLUMN {col_name} {col_type}"))
                db.commit()
                logger.info(f"[boot] ALTER device ADD {col_name} ({col_type})")
            else:
                logger.info(f"[boot] device.{col_name} already exists, skip ALTER")
        # 索引（IF NOT EXISTS 防重复）
        for idx_sql in [
            "CREATE INDEX IF NOT EXISTS ix_device_llm_provider_id ON device(llm_provider_id)",
            "CREATE INDEX IF NOT EXISTS ix_device_stt_provider_id ON device(stt_provider_id)",
            "CREATE INDEX IF NOT EXISTS ix_device_tts_provider_id ON device(tts_provider_id)",
        ]:
            db.execute(text(idx_sql))
        db.commit()

        # ---- 2026-08-30 ModelPricing 扩 provider_type + 复合唯一约束 ----
        mp_cols = [row[1] for row in db.execute(text("PRAGMA table_info(model_pricing)")).fetchall()]
        if mp_cols:
            if "provider_type" not in mp_cols:
                # 老数据全部归类为 LLM（保持向后兼容）
                db.execute(text("ALTER TABLE model_pricing ADD COLUMN provider_type VARCHAR(16) DEFAULT 'llm'"))
                db.execute(text("UPDATE model_pricing SET provider_type='llm' WHERE provider_type IS NULL"))
                db.execute(text("CREATE INDEX IF NOT EXISTS ix_model_pricing_provider_type ON model_pricing(provider_type)"))
                db.commit()
                logger.info("[boot] ALTER model_pricing ADD provider_type (legacy db upgrade)")
            # 把 model_name 字段长度放宽到 128（老库 64 → 新库 128）
            try:
                # SQLite 不支持直接改列长度，跳过；新库模型/老库 64 字符够用
                pass
            except Exception:
                pass
            # 重建复合唯一约束：先看 sqlite_master
            unique_idx = db.execute(text(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='model_pricing' AND name='uq_pricing_type_model'"
            )).fetchone()
            if not unique_idx:
                # 删除老的 model_name unique 索引（SQLite 不支持 IF EXISTS 删 unique 索引；先查再删）
                old_uniq = db.execute(text(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name='model_pricing' AND name='sqlite_autoindex_model_pricing_1'"
                )).fetchone()
                if old_uniq:
                    try:
                        db.execute(text("DROP INDEX sqlite_autoindex_model_pricing_1"))
                    except Exception as e:
                        logger.warning(f"[boot] drop old autoindex failed (likely legacy db): {e}")
                # 给老 model_name 索引保留
                db.execute(text("CREATE INDEX IF NOT EXISTS ix_model_pricing_model_name ON model_pricing(model_name)"))
                # 复合唯一（provider_type, model_name）
                db.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_pricing_type_model ON model_pricing(provider_type, model_name)"
                ))
                db.commit()
                logger.info("[boot] model_pricing: rebuilt unique constraint to (provider_type, model_name)")

        # ---- 2026-08-30 新表 changelog（create_all 兜底；老库可手动重跑）----
        # changelog 是新表，create_all 会建好；这里再幂等确认一次
        from app.models import Changelog  # noqa
        # create_all 在 init_db() 已跑过，理论上 changelog 已建好；老库若没建（极端），这里再 ensure
        chk_exists = db.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='changelog'"
        )).fetchone()
        if not chk_exists:
            db.execute(text("""
                CREATE TABLE changelog (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version VARCHAR(32) NOT NULL,
                    title VARCHAR(128) NOT NULL,
                    content TEXT NOT NULL,
                    category VARCHAR(16) NOT NULL DEFAULT 'release',
                    is_pinned BOOLEAN NOT NULL DEFAULT 0,
                    is_published BOOLEAN NOT NULL DEFAULT 1,
                    released_at DATETIME NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_changelog_version ON changelog(version)"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_changelog_category ON changelog(category)"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_changelog_is_published ON changelog(is_published)"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_changelog_released_at ON changelog(released_at)"))
            db.commit()
            logger.info("[boot] CREATE TABLE changelog (legacy db upgrade)")

        # ---- 2026-08-29 后台改版：live_dialog_message 补列（幂等）----
        # script_item 是新表，create_all 兜底；这里只处理老表加列
        live_msg_cols = [row[1] for row in db.execute(text("PRAGMA table_info(live_dialog_message)")).fetchall()]
        if live_msg_cols and "gift_count" not in live_msg_cols:
            db.execute(text("ALTER TABLE live_dialog_message ADD COLUMN gift_count INTEGER"))
            db.commit()
            logger.info("[boot] ALTER live_dialog_message ADD gift_count (legacy db upgrade)")

        # ---- 需求28/29（2026-09-16）：系统公告表 + 每日限时两列（幂等）----
        # ⚠️ 实现抽到 app/schema_migrations.py 共享模块：8000 与 8888 共用同一份 SQL，
        #    根治"改了一处忘了另一处"（历史上需求22、av96 都踩过）。8888 侧同函数调用。
        from app.models import Announcement  # noqa  （确保模型已注册到 metadata）
        from app.schema_migrations import ensure_req28_29, ensure_profit
        _mig = ensure_req28_29(db, logger)
        _mig_profit = ensure_profit(db, logger)
        if any(_mig_profit.values()):
            logger.info("[boot] profit migration applied: %s", _mig_profit)
        db.commit()
        if any(_mig.values()):
            logger.info("[boot] req28/29 migration applied: %s", _mig)

        # ---- 2026-08-29 话术库迁移客户中心：script_item 加 customer_id 归属（幂等）----
        script_cols = [row[1] for row in db.execute(text("PRAGMA table_info(script_item)")).fetchall()]
        if script_cols and "customer_id" not in script_cols:
            db.execute(text("ALTER TABLE script_item ADD COLUMN customer_id INTEGER"))
            db.commit()
            logger.info("[boot] ALTER script_item ADD customer_id (legacy db upgrade)")
        db.execute(text("CREATE INDEX IF NOT EXISTS ix_script_item_customer_id ON script_item(customer_id)"))
        db.commit()

        # ---- 2026-09-07 av80 carousel 逐条播：script_item 加 type（fixed/generated）----
        # 旧数据默认 fixed（客户手写成品话术直接直读）；LLM 提炼的 generated 提纲由 speech_config_gen 显式写 generated
        if script_cols and "type" not in script_cols:
            db.execute(text("ALTER TABLE script_item ADD COLUMN type VARCHAR(16) DEFAULT 'fixed'"))
            db.commit()
            logger.info("[boot] ALTER script_item ADD type (carousel per-line)")

        # ---- 2026-09-01 功能⑨ 微信提醒：customer 加 pushplus 3 列 + device 加 stream_alert_at（幂等）----
        cust_cols = [row[1] for row in db.execute(text("PRAGMA table_info(customer)")).fetchall()]
        for col_name, col_type in [
            ("pushplus_token", "VARCHAR(64)"),
            ("notify_flags", "VARCHAR(64) DEFAULT ''"),
            ("balance_alert_at", "DATETIME"),
        ]:
            if col_name not in cust_cols:
                db.execute(text(f"ALTER TABLE customer ADD COLUMN {col_name} {col_type}"))
                db.commit()
                logger.info(f"[boot] ALTER customer ADD {col_name} (wechat notify)")
        dev_cols2 = [row[1] for row in db.execute(text("PRAGMA table_info(device)")).fetchall()]
        if "stream_alert_at" not in dev_cols2:
            db.execute(text("ALTER TABLE device ADD COLUMN stream_alert_at DATETIME"))
            db.commit()
            logger.info("[boot] ALTER device ADD stream_alert_at (wechat notify)")
        # ---- 2026-09-04 需求22 算力码（订阅天数卡）：customer 加 2 列（幂等）----
        for col_name, col_type in [
            ("compute_expires_at", "DATETIME"),
            ("compute_activated_at", "DATETIME"),
        ]:
            if col_name not in cust_cols:
                db.execute(text(f"ALTER TABLE customer ADD COLUMN {col_name} {col_type}"))
                db.commit()
                logger.info(f"[boot] ALTER customer ADD {col_name} (compute code)")
        db.commit()

        # ---- 2026-09-02 av48 本地服务模式：speech_config 加 4 列（幂等）----
        sc_cols = [row[1] for row in db.execute(text("PRAGMA table_info(speech_config)")).fetchall()]
        for col_name, col_type in [
            ("store_address", "VARCHAR(256)"),
            ("business_hours", "VARCHAR(128)"),
            ("local_packages_json", "TEXT"),
            ("local_service_type", "VARCHAR(32)"),
        ]:
            if col_name not in sc_cols:
                db.execute(text(f"ALTER TABLE speech_config ADD COLUMN {col_name} {col_type}"))
                db.commit()
                logger.info(f"[boot] ALTER speech_config ADD {col_name} (local mode)")

        # ---- 2026-09-02 专家模式(参考站 1:1)：speech_config 加 direct_plan_json（幂等）----
        sc_cols3 = [row[1] for row in db.execute(text("PRAGMA table_info(speech_config)")).fetchall()]
        if "direct_plan_json" not in sc_cols3:
            db.execute(text("ALTER TABLE speech_config ADD COLUMN direct_plan_json TEXT"))
            db.commit()
            logger.info("[boot] ALTER speech_config ADD direct_plan_json (expert direct_plan)")

        # ---- 2026-09-06 av75 成功侧温和提示：speech_config 加 gen_notice（幂等）----
        # 与 last_error(失败/降级) 分离，存「生成成功但需温和告知」的中性提示（如合规优化剔除）。
        sc_cols4 = [row[1] for row in db.execute(text("PRAGMA table_info(speech_config)")).fetchall()]
        if "gen_notice" not in sc_cols4:
            db.execute(text("ALTER TABLE speech_config ADD COLUMN gen_notice VARCHAR(256)"))
            db.commit()
            logger.info("[boot] ALTER speech_config ADD gen_notice (success-side notice)")

        # ---- 2026-09-11 av96-3 商家刷屏过滤：speech_config 加 flood_filter_names（幂等）----
        # 客户维护的商家/运营昵称名单；这些号发言照常落库但不触发 AI 应答。
        sc_cols5 = [row[1] for row in db.execute(text("PRAGMA table_info(speech_config)")).fetchall()]
        if "flood_filter_names" not in sc_cols5:
            db.execute(text("ALTER TABLE speech_config ADD COLUMN flood_filter_names TEXT"))
            db.commit()
            logger.info("[boot] ALTER speech_config ADD flood_filter_names (av96-3 flood filter)")
        db.commit()

        # ---- 2026-09-12 av102 代理功能：admin 加 phone / agent_code / permissions / remark（幂等）----
        # 老库的 admin 表没有这几列，create_all 不会加列，必须显式 ALTER。
        admin_cols = [row[1] for row in db.execute(text("PRAGMA table_info(admin)")).fetchall()]
        for col_name, col_type in [
            ("phone", "VARCHAR(32)"),
            ("agent_code", "VARCHAR(32)"),
            ("permissions", "TEXT"),
            ("remark", "VARCHAR(200)"),
        ]:
            if col_name not in admin_cols:
                db.execute(text(f"ALTER TABLE admin ADD COLUMN {col_name} {col_type}"))
                logger.info(f"[boot] ALTER admin ADD {col_name} (av102 agent)")
        db.commit()

        # 历史 admin 账号回填 agent_code（空值才填，幂等）：
        # 代理必须有自己的路径前缀才能生成客户登录地址，否则 /a//client/login。
        try:
            blank = db.execute(text(
                "SELECT id, username FROM admin "
                "WHERE (agent_code IS NULL OR agent_code='') AND username <> :su"
            ), {"su": settings.init_admin_username}).fetchall()
            for _id, _uname in blank:
                _code = _make_agent_code(_uname or f"ag{_id}")
                db.execute(text("UPDATE admin SET agent_code=:c WHERE id=:i"),
                           {"c": _code, "i": _id})
                logger.info(f"[boot] backfill agent_code for admin id={_id}: {_code}")
            db.commit()
        except Exception as _e:
            logger.warning(f"[boot] backfill agent_code skipped: {_e}")
            db.rollback()

        try:
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_admin_phone ON admin(phone)"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_admin_agent_code ON admin(agent_code)"))
            db.commit()
        except Exception as _e:
            logger.warning(f"[boot] create admin index skipped: {_e}")
            db.rollback()

        # ---- 2026-09-12 av102 代理功能：device / customer 的 agent_id 索引（幂等）----
        # 列本身早就存在（预留字段），但一直没建索引；代理后台按 agent_id 过滤要用。
        for tbl, col in [("device", "agent_id"), ("customer", "agent_id")]:
            try:
                db.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{tbl}_{col} ON {tbl}({col})"))
                db.commit()
            except Exception as _e:
                logger.warning(f"[boot] create index {tbl}.{col} skipped: {_e}")
                db.rollback()

    # 2) 初始 admin + 默认模型定价
    with SessionLocal() as db:
        if not db.query(Admin).filter_by(username=settings.init_admin_username).first():
            if settings.init_admin_password:
                admin = Admin(
                    username=settings.init_admin_username,
                    password_hash=hash_password(settings.init_admin_password),
                    name="超级管理员",
                    role="super",
                )
                db.add(admin)
                logger.info(f"[boot] init admin created: {settings.init_admin_username}")
            else:
                logger.warning(
                    "[boot] FANYUE_INIT_ADMIN_PASSWORD 未配置，跳过初始管理员创建；"
                    "如需初始化请在 .env 中设置该变量后重启"
                )

        # 默认模型定价（演示用）
        default_pricing = [
            ("deepseek-chat", "DeepSeek-V3", 10, 15),       # input 10 分/1k, output 15 分/1k
            ("gpt-4o-mini", "GPT-4o-mini", 20, 60),
            ("qwen-turbo", "通义千问 Turbo", 5, 8),
            ("local-mock", "本地 Mock 模型", 1, 1),
        ]
        for model_name, display_name, inp, out in default_pricing:
            if not db.query(ModelPricing).filter_by(provider_type="llm", model_name=model_name).first():
                db.add(ModelPricing(
                    provider_type="llm",
                    model_name=model_name, display_name=display_name,
                    input_price_cents=inp, output_price_cents=out, enabled=True,
                ))
                logger.info(f"[boot] init model pricing: {model_name}")

        # ---- 2026-08-29 LLM 厂商预设种子：同名忽略，没有就新增（幂等）----
        # api_key 为占位符，需管理员在后台展开「完整字段」填真实 Key 后再启用
        from app.models import LLMProvider
        llm_seed = [
            # name, base_url, model, priority, note
            ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-v4-flash", 10,
             "深度求索。Key 在 platform.deepseek.com 申请"),
            ("通义千问", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus", 20,
             "阿里云百炼 DashScope。Key 在 bailian.console.aliyun.com 申请"),
            ("智谱GLM", "https://open.bigmodel.cn/api/paas/v4", "glm-4.5-flash", 30,
             "glm-4.5-flash/glm-4-flash 免费。Key 在 open.bigmodel.cn 申请"),
            ("豆包", "https://ark.cn-beijing.volces.com/api/v3", "doubao-seed-evolving", 40,
             "火山方舟。Key 在 console.volcengine.com/ark 申请"),
        ]
        for _name, _base, _model, _prio, _note in llm_seed:
            if db.query(LLMProvider).filter_by(name=_name).first():
                continue  # 已存在同名 → 忽略
            db.add(LLMProvider(
                name=_name, provider_kind="openai",
                base_url=_base, api_key="sk-请配置",
                model_name=_model, priority=_prio,
                enabled=False, note=_note,
            ))
            logger.info(f"[boot] seed llm provider: {_name} (disabled, api_key placeholder)")

        db.commit()

    logger.info("[boot] ready, listening on http://{}:{}".format(settings.host, settings.port))

    # 3) 启动后台 cleanup 任务 — 60s 扫一次 device_manager，剔除幽灵设备
    #    参考 AI-XiaoPi (https://github.com/sysgiven/AI-XiaoPi) service.py _periodic_cleanup
    from app.services.device_manager import device_manager

    async def _device_cleanup_loop():
        while True:
            try:
                await asyncio.sleep(60)
                cleaned = await device_manager.cleanup_disconnected()
                if cleaned:
                    logger.info(f"[cleanup] removed {len(cleaned)} stale devices: {cleaned}")
            except asyncio.CancelledError:
                logger.info("[cleanup] task cancelled, exiting")
                break
            except Exception as e:
                logger.exception(f"[cleanup] loop error: {e}")

    cleanup_task = asyncio.create_task(_device_cleanup_loop())
    logger.info("[boot] device cleanup task started (60s interval)")

    # 4) 功能⑨ 微信提醒：推流异常监控 — 直播中（live_mode=auto）设备离线 → 推送提醒
    #    参考站「推流异常」开关；凡越映射 = 直播中设备掉线（无法播报）
    from app.services import pushplus

    async def _stream_monitor_loop():
        while True:
            try:
                await asyncio.sleep(120)  # 2 分钟扫一次
                from datetime import datetime, timedelta
                from app.models import Device
                with SessionLocal() as db:
                    devs = db.query(Device).filter(Device.live_mode == "auto").all()
                    now = datetime.utcnow()
                    for dev in devs:
                        # 设备离线：MAC 不在在线注册表（cleanup 已把断开设备移出）
                        online = bool(dev.mac) and device_manager.get(dev.mac) is not None
                        if not online:
                            # 刚开播 5 分钟内不判异常（给固件连网留缓冲）
                            if dev.live_started_at and (now - dev.live_started_at).total_seconds() < 300:
                                continue
                            # 30 分钟内已提醒过 → 跳过（防轰炸）
                            if dev.stream_alert_at and (now - dev.stream_alert_at).total_seconds() < 1800:
                                continue
                            if dev.customer_id:
                                try:
                                    pushplus.push_to_customer(
                                        db, dev.customer_id, pushplus.EVENT_STREAM_ERROR,
                                        "直播推流异常",
                                        f"设备 {dev.device_id} 正在直播值守但已离线超过 5 分钟，"
                                        f"弹幕可能无法播报。请检查设备电源和网络。",
                                    )
                                except Exception as e:
                                    logger.exception(f"[stream monitor] push failed: {e}")
                            dev.stream_alert_at = now
                        else:
                            # 恢复在线 → 重置提醒标记（下次异常会重新提醒）
                            if dev.stream_alert_at:
                                dev.stream_alert_at = None
                    db.commit()
            except asyncio.CancelledError:
                logger.info("[stream monitor] task cancelled, exiting")
                break
            except Exception as e:
                logger.exception(f"[stream monitor] loop error: {e}")

    stream_task = asyncio.create_task(_stream_monitor_loop())
    logger.info("[boot] stream monitor task started (120s interval, pushplus)")

    try:
        yield
    finally:
        # shutdown：取消 cleanup 任务
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass
        stream_task.cancel()
        try:
            await stream_task
        except asyncio.CancelledError:
            pass
        logger.info("[shutdown] device cleanup task stopped")
        logger.info("[shutdown] stream monitor task stopped")
        logger.info("[shutdown] bye")


# ---------- app ----------

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
    debug=settings.debug,
)

# 静态文件 + 模板
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")
app.state.templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))

# 模板全局变量（方便模板直接拿到 me）
app.state.templates.env.globals["APP_NAME"] = settings.app_name
app.state.templates.env.globals["APP_VERSION"] = settings.app_version

# av102：base.html 里 {% if is_agent_view %} 需要一个默认值。
# 总后台（admin.py）渲染时不传这两个变量，若不设默认，
# Jinja2 的 Undefined 虽不会在本模板里报错，但会污染 __bool__ 语义，
# 且未来若切 StrictUndefined 会直接 500。此处给安全默认值兜底。
# 注意：上下文变量优先级高于 globals，agent.py 传 True 时不受影响。
app.state.templates.env.globals["is_agent_view"] = False
app.state.templates.env.globals["agent_nav"] = []


# ============================================================
# av104 强制绑定闸门：客户名下没有设备 → 后台全站弹窗要求先绑激活码
# ------------------------------------------------------------
# base.html 里调用 `customer_bind_gate(request)`：
#   返回 dict（需要弹窗）或 None（不需要）。
#
# 为什么做成 Jinja 全局函数而不是给每个路由传参：
#   客户后台有 80+ 个路由都渲染 base.html，逐个加参数必然漏；
#   函数里自己查会话 + 查库，一处生效、全站一致。
#
# 安全兜底：**任何异常都返回 None**。闸门只是引导，绝不能因为一次查库失败
# 把整个客户后台弄成 500。宁可漏弹窗，不可打不开。
# ============================================================

_BIND_GATE_MISS = object()


def _customer_bind_gate(request):
    """客户已登录且名下无任何设备 → 返回 {"need_bind": True, ...}，否则 None。

    结果按请求缓存（request.state），同一页面多次引用只查一次库。
    """
    try:
        cached = getattr(request.state, "_bind_gate", _BIND_GATE_MISS)
        if cached is not _BIND_GATE_MISS:
            return cached

        result = None
        from app.auth import current_customer
        me = current_customer(request)
        if me and me.get("id"):
            from app.db import SessionLocal
            from app.models import Customer, Device
            db = SessionLocal()
            try:
                c = db.query(Customer).filter_by(id=me["id"]).first()
                if c is not None:
                    bound = (db.query(Device)
                             .filter(Device.customer_id == c.id)
                             .count())
                    if bound == 0:
                        result = {
                            "need_bind": True,
                            "phone": c.phone,
                            "nickname": c.nickname or "",
                        }
            finally:
                db.close()

        request.state._bind_gate = result
        return result
    except Exception:
        logger.exception("[bind-gate] check failed (non-fatal, 放行不弹窗)")
        return None


app.state.templates.env.globals["customer_bind_gate"] = _customer_bind_gate


def _localtime_filter(dt, fmt="%Y-%m-%d %H:%M:%S"):
    """数据库存的 UTC 时间，渲染时统一加 8 小时转北京时间。"""
    if not dt:
        return ""
    return (dt + timedelta(hours=8)).strftime(fmt)


app.state.templates.env.filters["localtime"] = _localtime_filter


def _markdown_filter(md):
    """Markdown 渲染（白名单 + html.escape），admin.py 里的公共函数"""
    from app.routers.admin import render_markdown
    return render_markdown(md or "")


app.state.templates.env.filters["markdown"] = _markdown_filter


def _from_json_filter(s, default=None):
    """JSON 字符串 → Python 对象（直播话术配置：把 product_links_json 解析回数组）"""
    if not s:
        return default if default is not None else []
    try:
        import json as _json
        return _json.loads(s)
    except Exception:
        return default if default is not None else []


app.state.templates.env.filters["from_json"] = _from_json_filter


@app.middleware("http")
async def add_session_middleware(request: Request, call_next):
    """Session 中间件 + 信任 nginx 反代的 X-Forwarded-Proto

    不信任的话，FastAPI/Starlette 用 TCP 协议（容器内 http），
    307 重定向会返 http://... 而不是 https://...，
    浏览器要么拒绝降级要么 ERR。
    """
    if request.headers.get("x-forwarded-proto") == "https":
        request.scope["scheme"] = "https"
    response = await call_next(request)
    return response


from starlette.middleware.sessions import SessionMiddleware
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key,
                    session_cookie=settings.session_cookie_name,
                    max_age=settings.session_max_age)

# 路由
app.include_router(admin_router.router)
app.include_router(agent_router.router)     # av102 代理后台（/agent/）
app.include_router(client_router.router)
# av102 代理专属客户入口 /a/{agent_code}/client/...（无前缀 router，勿合并进 client_router）
app.include_router(client_router.agent_client_router)
app.include_router(device_router.router)
app.include_router(xiaozhi_compat_router.router)


@app.get("/")
def root():
    # av105 隐私：根路径是公网匿名可访问的，原先在这里回吐后台地址，
    # 等于把后台入口白送出去。后台路径一律不出现在任何公开响应里。
    return {
        "name": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "agent": "/agent/login",
        "client": "/client/",
        "device_api": "/api/device/activate",
    }


@app.get("/health")
def health():
    return {"ok": True, "ts": __import__("datetime").datetime.utcnow().isoformat() + "Z"}
