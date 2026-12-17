"""SQLAlchemy 数据模型"""
from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Boolean, DateTime, ForeignKey, Text,
    UniqueConstraint, Index,
)
from sqlalchemy.orm import relationship

from app.db import Base


class Admin(Base):
    """代理/管理员账号"""
    __tablename__ = "admin"

    id = Column(Integer, primary_key=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    password_hash = Column(String(128), nullable=False)
    name = Column(String(64))
    role = Column(String(32), default="agent", nullable=False)  # super/agent
    is_active = Column(Boolean, default=True, nullable=False)
    last_login_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    # ---- 2026-09-12 代理功能 ----
    # 代理登录账号用手机号（super 账号可不填）；username 仍保留唯一索引，创建代理时
    # 统一写成 "agent_<phone>" 占位，实际登录入口只认 phone。
    phone = Column(String(32), index=True)  # 代理手机号（代理登录账号）
    agent_code = Column(String(32), unique=True, index=True)  # 路径前缀 slug：客户登录地址 https://<你的域名>/a/<agent_code>/
    # 权限位：JSON 字符串，如 {"modules":["customers","devices"],"can_recharge":true}
    # 空字符串/NULL = 无任何权限（新代理默认全关，由总后台勾选）
    permissions = Column(Text, default="")
    remark = Column(String(200))  # 总后台备注（公司名/联系人等）


class Customer(Base):
    """客户（最终用户）"""
    __tablename__ = "customer"

    id = Column(Integer, primary_key=True)
    phone = Column(String(32), unique=True, nullable=False, index=True)
    password_hash = Column(String(128), nullable=False)
    nickname = Column(String(64))
    email = Column(String(120), index=True)  # 找回密码用（可选，注册时可填）
    agent_id = Column(Integer, ForeignKey("admin.id"), index=True)
    balance_cents = Column(Integer, default=0, nullable=False)  # 单位：分
    is_active = Column(Boolean, default=True, nullable=False)
    last_login_at = Column(DateTime)
    # ---- 2026-09-01 微信提醒（功能⑨，pushplus）----
    pushplus_token = Column(String(64))  # pushplus.plus 微信推送 token（客户自配）
    notify_flags = Column(String(64), default="")  # 逗号分隔开关：bind,onair,expire,stream_error
    balance_alert_at = Column(DateTime)  # 上次「余额不足」提醒时间（防重复，24h 内不重复发）
    # ---- 2026-09-04 需求22 算力码（订阅天数卡，账号级共享池）----
    # 客户激活算力码后，名下所有设备共享该有效期；激活多码到期时间向后顺延
    compute_expires_at = Column(DateTime)  # 账号算力订阅最迟到期时间；NULL/已过期=无有效算力，设备停用
    compute_activated_at = Column(DateTime)  # 最近一次激活算力码时间（展示用）
    # ---- 需求29（2026-09-16）每日直播限时 ----
    # 0 = 不限时；>0 = 每天（北京时间自然日）最多可播 N 小时，到时拦截开播 + 运行中强制停播。
    # 由算力码的 daily_hours 在激活时写入（码上为 0 则不动本值，避免误解除已有上限）。
    daily_live_limit_hours = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    devices = relationship("Device", back_populates="customer", lazy="dynamic")


class PasswordResetToken(Base):
    """密码重置 token（邮件重置密码用）"""
    __tablename__ = "password_reset_token"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    token = Column(String(64), unique=True, nullable=False, index=True)  # URL safe
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime)  # NULL=未使用；非NULL=使用时间（防重放）
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class Device(Base):
    """硬件设备"""
    __tablename__ = "device"

    id = Column(Integer, primary_key=True)
    device_id = Column(String(16), unique=True, nullable=False, index=True)
    mac = Column(String(32), unique=True, index=True)
    client_id = Column(String(64), index=True)
    agent_id = Column(Integer, ForeignKey("admin.id"), index=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), index=True)
    hardware_model = Column(String(32), default="bread-compact-wifi", nullable=False)
    firmware_version = Column(String(32))
    status = Column(String(16), default="pending", nullable=False, index=True)  # pending/active/bound/frozen
    bound_at = Column(DateTime)
    last_seen_at = Column(DateTime)
    last_ip = Column(String(64))
    activation_code = Column(String(6), index=True)  # 设备首次 OTA 时生成的 6 位数字激活码（未绑定前）
    remark = Column(String(256))
    tts_voice = Column(String(128))  # 每设备自定义 TTS 音色（覆盖 provider 默认）
    # ---- 抖音直播助手（2026-08-27 新增）----
    # 客户把 ESP32 设备放在抖音直播间，让 AI 卖货机器人帮自己值班回答客户问题
    # 直播间 URL 由客户在「客户中心/直播助手」填入；room_id 由后端解析
    # 弹幕由主播本地 Windows 电脑 DouyinBarrageGrab 抓取后通过 ws://推送到云端
    live_url = Column(String(256))
    live_room_id = Column(String(32), index=True)  # 抖音真实 room_id（从 live_url 解析）
    live_mode = Column(String(16), default="off", nullable=False, index=True)  # off/auto
    live_barrage_token = Column(String(64), index=True)  # 鉴权 token（主播端抓取用）
    live_started_at = Column(DateTime)  # 客户点「开始直播」时间
    live_last_msg_at = Column(DateTime)  # 最近一条弹幕/AI 回复时间（用于探活）
    live_priority = Column(String(16), default="barrage", nullable=False)  # barrage=弹幕优先 / user=客户讲话优先（直播问答抢优先级）
    live_paused = Column(Boolean, default=False, nullable=False)  # 暂停播报软开关（2026-09-03 卖货机导播）：true=直播间仍在线(弹幕照常采集展示)但 AI 不主动播报
    room_ref_id = Column(Integer, index=True)  # 关联的直播间（live_room.id）；NULL=未关联（2026-09-01 直播间管理）
    stream_alert_at = Column(DateTime)  # 上次「推流异常」提醒时间（2026-09-01 微信提醒，30 分钟内不重复发）
    ai_role = Column(String(32), default="默认助手", nullable=False)  # 客户在客户中心选的 AI 角色
    # ---- 2026-08-29 卖货三步配置（音色设置.txt 需求）----
    role_prompt_mode = Column(String(16), default="preset", nullable=False)  # preset=角色预设 / custom=客户自定义
    custom_prompt = Column(Text)  # role_prompt_mode=custom 时的自定义人设系统提示词
    carousel_product_ids = Column(String(512))  # 无弹幕轮播商品（话术库 product_name 列表，逗号分隔）；空=不轮播
    # ---- 2026-09-06 av78 开播台本场上架商品：product_lib.id 逗号分隔（有序）。开播时从商品库选中，
    # 整套配置跟随首个商品写 SpeechConfig，弹幕回复/轮播只在本场上架商品内取话术（根治串品）----
    live_product_ids = Column(String(512))  # 本场上架商品（product_lib.id 列表，逗号分隔）；空=沿用设备现有配置商品
    carousel_interval = Column(Integer, default=60, nullable=False)  # 无弹幕轮播触发秒数（最近弹幕/AI发言后）
    carousel_index = Column(Integer, default=0, nullable=False)  # 轮播游标（下次讲 products[i]）
    carousel_mode = Column(String(16), default="cold", nullable=False)  # cold=冷场触发（默认）/ fixed=固定节奏定时播（2026-09-01）
    anti_cold_enabled = Column(Boolean, default=True, nullable=False)  # 防冷场开关（2026-09-03 开播台 console）：true=冷场自动讲品；false=彻底关闭轮播/防冷场
    manual_wake = Column(Boolean, default=False, nullable=False)  # 人工唤醒开关（2026-09-04 开播台 console）：true=屏蔽外界现场声被识别应答（麦克风现场声不送 STT），需人工唤醒词/开播台操作触发
    # ---- 2026-09-01 销售模式模板（功能⑥）：retail=商品零售 / local=本地服务 / no_product=无商品 ----
    # （AI 角色页已下线：persona_id/rule_ids/customer_persona/customer_rule 于 2026-09-07 移除，
    #   人设改由直播话术配置 SpeechConfig.persona_prompt 承载）
    sales_mode = Column(String(16), default="retail", nullable=False)
    # ---- 2026-08-30 客户自选 LLM/STT/TTS 模型（每设备覆盖 admin priority 选路）----
    llm_provider_id = Column(Integer, index=True)  # 客户自选 LLMProvider.id；NULL=按 admin priority 选路
    llm_model = Column(String(128))  # 客户自选 LLM model_name（写到对应 provider 自己的可填模型名上）
    stt_provider_id = Column(Integer, index=True)  # 客户自选 STTProvider.id；NULL=按 admin priority
    stt_model = Column(String(128))  # 客户自选 STT 模型名（如 whisper-1 / qwen3-asr-flash）
    tts_provider_id = Column(Integer, index=True)  # 客户自选 TTSProvider.id；NULL=按 admin priority
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    customer = relationship("Customer", back_populates="devices")

    __table_args__ = (
        Index("ix_device_status_customer", "status", "customer_id"),
    )


class Course(Base):
    """凡越知识库课程（从自建知识库站点同步过来供 AI 查询）"""
    __tablename__ = "course"

    id = Column(Integer, primary_key=True)
    title = Column(String(128), nullable=False, index=True)
    category = Column(String(64), index=True)  # 抖音运营 / AI 工具 / 小红书 / 视频剪辑 ...
    description = Column(Text)
    price_cents = Column(Integer, default=0, nullable=False)
    original_price_cents = Column(Integer)
    cover_url = Column(String(256))
    pan_url = Column(String(256))  # 网盘链接
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    sort_order = Column(Integer, default=0, nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class ScriptItem(Base):
    """商品话术（2026-08-29：迁移到客户中心，归属客户本人维护）

    一个商品（product）下挂 N 条话术；客户在「客户中心/话术库」单选/多选启用哪些话术，
    直播时启用的产品话术会注入**该客户设备**弹幕 AI 的 system prompt。
    """
    __tablename__ = "script_item"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), index=True)  # 归属客户（老库迁移前数据为 NULL）
    product_name = Column(String(128), nullable=False, index=True)  # 商品名
    title = Column(String(128), nullable=False)  # 话术标题（如"开场白"）
    content = Column(Text, nullable=False)  # 话术正文（AI 直接引用）
    # 话术类型：fixed=固定话术（一字不差直读）/ generated=生成话术（content 存简短指令，发声前由 LLM 扩写成完整口播）
    type = Column(String(16), default="fixed", nullable=False, server_default="fixed")
    enabled = Column(Boolean, default=True, nullable=False, index=True)  # 启用=直播时注入
    sort_order = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class DialogSession(Base):
    """对话会话历史（持久化每设备的多轮对话，供后台查看）"""
    __tablename__ = "dialog_session"

    id = Column(Integer, primary_key=True)
    session_id = Column(String(32), unique=True, nullable=False, index=True)
    device_id = Column(Integer, ForeignKey("device.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    title = Column(String(128))  # 自动摘要（首条用户消息前 20 字）
    message_count = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_active_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    closed_at = Column(DateTime)


class DialogMessage(Base):
    """对话消息（按 session 持久化）"""
    __tablename__ = "dialog_message"

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dialog_session.id"), nullable=False, index=True)
    role = Column(String(16), nullable=False)  # user/assistant/tool/system
    content = Column(Text)
    name = Column(String(64))  # tool name
    tool_call_id = Column(String(64))
    tool_calls_json = Column(Text)  # assistant 的 tool_calls
    prompt_tokens = Column(Integer)
    completion_tokens = Column(Integer)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class ModelPricing(Base):
    """模型定价（每 1000 token 多少钱，单位：分）

    2026-08-30 扩展：加 provider_type 区分 LLM/STT/TTS。model_name 改为 (provider_type, model_name) 复合唯一，
    避免 LLM 和 TTS 都叫 "tts-1" 的 model_name 互相覆盖。已存在老数据（provider_type 为 NULL）→ 视作 LLM。
    """
    __tablename__ = "model_pricing"

    id = Column(Integer, primary_key=True)
    provider_type = Column(String(16), default="llm", nullable=False, index=True)  # llm / stt / tts
    model_name = Column(String(128), nullable=False, index=True)  # 去掉 unique（移到 __table_args__）
    display_name = Column(String(64))
    input_price_cents = Column(Integer, nullable=False, default=0)  # 每 1k input token 多少分
    output_price_cents = Column(Integer, nullable=False, default=0)
    enabled = Column(Boolean, default=True, nullable=False)
    note = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("provider_type", "model_name", name="uq_pricing_type_model"),
    )


class WalletLog(Base):
    """钱包流水"""
    __tablename__ = "wallet_log"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    type = Column(String(16), nullable=False)  # recharge/consume/refund
    amount_cents = Column(Integer, nullable=False)  # 正数加款，负数扣款
    balance_after_cents = Column(Integer, nullable=False)
    ref_order_id = Column(String(64), index=True)  # 关联 recharge_order / llm_order
    note = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class LLMOrder(Base):
    """LLM 推理订单"""
    __tablename__ = "llm_order"

    id = Column(Integer, primary_key=True)
    order_id = Column(String(32), unique=True, nullable=False, index=True)
    device_id = Column(Integer, ForeignKey("device.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    model_name = Column(String(64), nullable=False)
    prompt_tokens = Column(Integer, default=0, nullable=False)
    completion_tokens = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)
    amount_cents = Column(Integer, default=0, nullable=False)
    status = Column(String(16), default="success", nullable=False, index=True)  # success/failed
    error_msg = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class RechargeOrder(Base):
    """充值订单"""
    __tablename__ = "recharge_order"

    id = Column(Integer, primary_key=True)
    order_id = Column(String(32), unique=True, nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    amount_cents = Column(Integer, nullable=False)
    pay_method = Column(String(16), default="wxpay", nullable=False)
    pay_status = Column(String(16), default="pending", nullable=False, index=True)  # pending/paid/refunded/closed
    pay_trade_no = Column(String(64), index=True)  # 微信交易号
    paid_at = Column(DateTime)
    note = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class AuditLog(Base):
    """审计日志"""
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True)
    actor_type = Column(String(16), nullable=False, index=True)  # admin/customer/device
    actor_id = Column(Integer, index=True)
    action = Column(String(64), nullable=False, index=True)  # login/recharge/price_change/...
    target = Column(String(128))
    detail = Column(Text)
    ip = Column(String(64))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


# ============================================================
# AI 服务 Provider 配置（LLM / STT / TTS）
# ============================================================
# 设计要点：
# - 一个 provider 代表一个外部服务（如 DeepSeek、阿里云通义、智谱）
# - 不同 provider 用不同的 base_url + api_key
# - priority 越小越优先；enabled=false 不参与选路
# - extra_config 存 provider 特有的字段（JSON 文本），如 STT 的采样率、TTS 的 voice
# - 调用时 services/llm.py 按 priority 选第一个 enabled 的 provider
# ============================================================


class LLMProvider(Base):
    """大语言模型 Provider（OpenAI 兼容协议）"""
    __tablename__ = "llm_provider"

    id = Column(Integer, primary_key=True)
    name = Column(String(64), unique=True, nullable=False, index=True)  # DeepSeek / 通义千问 / 智谱
    provider_kind = Column(String(32), nullable=False, default="openai")  # openai / anthropic
    base_url = Column(String(256), nullable=False)  # https://api.deepseek.com/v1
    api_key = Column(String(256), nullable=False)  # 明文存（管理后台内部使用）
    model_name = Column(String(128), nullable=False)  # deepseek-chat / qwen-turbo / glm-4-flash
    priority = Column(Integer, default=100, nullable=False, index=True)  # 数字小优先
    enabled = Column(Boolean, default=True, nullable=False, index=True)
    extra_config = Column(Text)  # JSON 字符串：temperature/max_tokens 等
    note = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class STTProvider(Base):
    """语音转文字 Provider"""
    __tablename__ = "stt_provider"

    id = Column(Integer, primary_key=True)
    name = Column(String(64), unique=True, nullable=False, index=True)  # 阿里云一句话 / OpenAI Whisper
    provider_kind = Column(String(32), nullable=False, default="aliyun_asr")  # aliyun_asr / openai_whisper
    base_url = Column(String(256))
    api_key = Column(String(256))
    model_name = Column(String(128))  # asr 模型名或 paraformer-v1
    priority = Column(Integer, default=100, nullable=False, index=True)
    enabled = Column(Boolean, default=True, nullable=False, index=True)
    extra_config = Column(Text)  # JSON: app_key/ak_id/ak_secret/sample_rate
    note = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class TTSProvider(Base):
    """文字转语音 Provider"""
    __tablename__ = "tts_provider"

    id = Column(Integer, primary_key=True)
    name = Column(String(64), unique=True, nullable=False, index=True)  # 阿里云语音合成 / OpenAI TTS
    provider_kind = Column(String(32), nullable=False, default="aliyun_tts")  # aliyun_tts / openai_tts / edge_tts
    base_url = Column(String(256))
    api_key = Column(String(256))
    model_name = Column(String(128))  # cosyvoice-v1 / tts-1 / zh-CN-XiaoxiaoNeural
    priority = Column(Integer, default=100, nullable=False, index=True)
    enabled = Column(Boolean, default=True, nullable=False, index=True)
    extra_config = Column(Text)  # JSON: voice/sample_rate/format/ak_id/ak_secret
    note = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


# ============================================================
# 系统更新日志（2026-08-30 新增）
# ============================================================
# admin 在后台「更新日志」菜单维护（增/改/删/置顶/草稿）
# ⚠️ 需求28（2026-09-16）：客户中心的展示入口已下线（去掉「最近更新」），
#    改为「公告」体系面向客户；本表保留供 admin 内部版本记录。
# ============================================================


class Changelog(Base):
    """系统更新日志"""
    __tablename__ = "changelog"

    id = Column(Integer, primary_key=True)
    version = Column(String(32), nullable=False, index=True)  # av21 / v1.2.0
    title = Column(String(128), nullable=False)  # 一句话标题
    content = Column(Text, nullable=False)  # markdown 正文（前台渲染时做白名单 sanitize）
    category = Column(String(16), default="release", nullable=False, index=True)  # release / fix / breaking
    is_pinned = Column(Boolean, default=False, nullable=False)  # 置顶（永远显示在最前）
    is_published = Column(Boolean, default=True, nullable=False, index=True)  # 草稿/发布（草稿只 admin 看）
    released_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


# ============================================================
# 系统公告（需求28，2026-09-16 新增）
# ============================================================
# admin 在后台「公告管理」撰写并发布 → 客户中心后台首页顶部横幅展示。
# 与 Changelog 的分工：
#   · Changelog = 版本更新记录（客户端入口已下线，只 admin 内部看）
#   · Announcement = 面向客户的运营通知（维护公告、活动通知、注意事项）
# 客户侧只读、不可写；展示的是 is_published=True 的记录。
# ============================================================


class Announcement(Base):
    """系统公告（面向客户）"""
    __tablename__ = "announcement"

    id = Column(Integer, primary_key=True)
    title = Column(String(128), nullable=False)
    content = Column(Text, nullable=False)  # markdown 正文（前台渲染走白名单 sanitize）
    level = Column(String(16), default="info", nullable=False)  # info / warning / success（决定横幅配色）
    is_pinned = Column(Boolean, default=False, nullable=False)  # 置顶（多个公告时排最前）
    is_published = Column(Boolean, default=True, nullable=False, index=True)  # 草稿/发布（草稿只 admin 看）
    published_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by = Column(Integer, index=True)  # admin.id
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_announcement_pub_pin", "is_published", "is_pinned"),
    )


# ============================================================
# 抖音直播助手（2026-08-27 新增）
# 业务流程：
#   1) 客户在「客户中心/直播助手」选设备 + 填抖音直播间 URL
#   2) 后端解析 room_id + 生成 live_barrage_token
#   3) 主播本地 Windows 跑 DouyinBarrageGrab，配置 ws://<你的服务器IP>:8888 + token
#   4) 弹幕通过 /api/live/feed 推送到云端
#   5) 后端按 room_id 找设备 → 串行化进 LLM → 走 xiaozhi_pipeline.py
#   6) AI 回答通过设备扬声器播出（同时落 LiveDialog 持久化）
# ============================================================


class LiveDialogSession(Base):
    """直播对话会话（每个设备同时只一个 live session，与 DialogSession 解耦）"""
    __tablename__ = "live_dialog_session"

    id = Column(Integer, primary_key=True)
    device_id = Column(Integer, ForeignKey("device.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    room_id = Column(String(32), nullable=False, index=True)  # 抖音真实 room_id
    live_url = Column(String(256))  # 原始 URL（用于后台展示）
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_active_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    closed_at = Column(DateTime)  # 客户点「停止直播」或设备离线超时
    barrage_count = Column(Integer, default=0, nullable=False)  # 累计接收弹幕
    reply_count = Column(Integer, default=0, nullable=False)  # 累计 AI 回复
    total_prompt_tokens = Column(Integer, default=0, nullable=False)
    total_completion_tokens = Column(Integer, default=0, nullable=False)
    total_amount_cents = Column(Integer, default=0, nullable=False)

    __table_args__ = (
        # 一个设备同一时间只能一个 live session（不强制 UNIQUE，但应用层控制）
        Index("ix_live_session_device_active", "device_id", "closed_at"),
    )


class LiveDialogMessage(Base):
    """直播对话单条消息（弹幕/AI 回复/礼物/关注/系统事件）"""
    __tablename__ = "live_dialog_message"

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("live_dialog_session.id"), nullable=False, index=True)
    msg_type = Column(String(16), nullable=False, index=True)  # barrage / reply / gift / follow / system
    direction = Column(String(8), nullable=False)  # in / out / log
    user_nick = Column(String(64))  # 弹幕发送者昵称
    content = Column(Text, nullable=False)
    gift_count = Column(Integer)  # 礼物数量（msg_type=gift 时有值）
    reply_to_msg_id = Column(Integer, ForeignKey("live_dialog_message.id"), index=True)  # AI 回复关联的弹幕
    prompt_tokens = Column(Integer)
    completion_tokens = Column(Integer)
    amount_cents = Column(Integer)
    error = Column(String(256))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class VoiceprintSample(Base):
    """声纹样本：客户/主播上传的录音文件元数据
    实际比对跑在 ESP32 本地或独立声纹服务（接口待定），云端只存样本与状态。
    """
    __tablename__ = "voiceprint_sample"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    device_id = Column(Integer, ForeignKey("device.id"), index=True)  # 可空：通用样本
    label = Column(String(64), nullable=False)  # 客户给样本起名：'老板/主播/小王'
    file_path = Column(String(256), nullable=False)  # 落盘相对路径
    file_size = Column(Integer, nullable=False)  # 字节
    duration_ms = Column(Integer)  # 录音时长（毫秒）
    mime_type = Column(String(32), default="audio/wav")
    status = Column(String(16), default="active", nullable=False)  # active/deleted
    note = Column(String(128))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class LiveRoom(Base):
    """直播间管理（2026-09-01 参考站 /rooms 落地）：客户级多平台房间

    设备通过 device.room_ref_id 关联直播间；在直播间管理页改房间号/名称
    会同步已关联设备的直播配置 —— 「换房间不用动设备配置」。
    platform 预留快手/视频号（即将开放），当前仅抖音可创建。
    """
    __tablename__ = "live_room"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    platform = Column(String(16), default="douyin", nullable=False)  # douyin/kuaishou/wechat
    room_name = Column(String(64), nullable=False)  # 直播间名称（≤30 字）
    room_number = Column(String(32), nullable=False)  # 房间号（纯数字）
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_live_room_customer_number", "customer_id", "room_number"),
    )


class CustomerBlacklist(Base):
    """客户黑名单（功能⑧，2026-09-01）：拉黑用户后弹幕/礼物/点赞全部静默丢弃

    - user_nick 必填（昵称），user_id 可选（平台用户ID，优先匹配）
    - 匹配规则：条目有 user_id 且弹幕带 user_id → 精确匹配 user_id；
      否则按昵称精确匹配
    """
    __tablename__ = "customer_blacklist"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    user_nick = Column(String(64), nullable=False)  # 昵称（必填）
    user_id = Column(String(64))  # 平台用户ID（可选，优先匹配）
    note = Column(String(128))  # 备注：拉黑原因
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_blacklist_customer_nick", "customer_id", "user_nick"),
    )


class SpeechConfig(Base):
    """直播话术配置（2026-09-01，参考站 /speech-config 1:1 克隆）

    一台 device 一份配置；客户在「直播话术配置」走三步向导后生成整套话术。

    - 智能模式：step1 选销售模式 → step2 填信息 → step3 一键 LLM 生成（异步）
    - 专家模式：在生成结果基础上逐项微调（销售模式 / 角色 / 卖点 / 售后 / 语气 / 音色）
    - 生成的话术统一写入 script_item（按 product_name 关联），与现有人工维护的话术库
      走同一张表，注入弹幕 AI 时无差异
    """
    __tablename__ = "speech_config"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    device_id = Column(Integer, ForeignKey("device.id"), nullable=False, index=True)
    # ---- 销售模式（与 sales_modes.SALES_MODES 对应）----
    sales_mode = Column(String(16), default="retail", nullable=False, index=True)
    # ---- 角色名称（销售模式自带 + 客户自定义）----
    role_name = Column(String(64))  # 客户填的「新疆水果哥」「美妆主播小美」之类
    # ---- 卖点/款式/优势（自然语言，<=500 字）----
    selling_points = Column(Text)
    # ---- 产品链接列表（JSON 数组：[{"name":..., "price":..., "promo":..., "url":...}]）----
    product_links_json = Column(Text)
    # ---- 售后政策：seven_return_freight / seven_return / store_pickup / custom ----
    after_sales = Column(String(32), default="seven_return_freight", nullable=False)
    custom_after_sales = Column(String(256))  # 售后政策=custom 时填自定义
    # ---- 本地服务模式（sales_mode=local）专属字段 ----
    store_address = Column(String(256))    # 门店地址
    business_hours = Column(String(128))   # 营业时间
    local_packages_json = Column(Text)     # 套餐列表（JSON 数组字符串：["1号套餐：...", ...]）
    local_service_type = Column(String(32))  # 服务方式：store_pickup 到店核销 / delivery 支持配送 / both 两者都支持
    # ---- 人设语气：passionate / professional / friendly ----
    tone = Column(String(16), default="passionate", nullable=False)
    # ---- 音色选择：tts_voice 的 name 或 device.tts_voice ----
    voice_id = Column(String(128))
    # ---- LLM 生成的完整 persona_prompt（注入 system_prompt 第一段）----
    persona_prompt = Column(Text)
    # ---- 状态：idle / generating / done / failed ----
    status = Column(String(16), default="idle", nullable=False, index=True)
    last_error = Column(String(256))  # 生成失败/降级原因（status=failed，或真 LLM 断连走本地兜底时）
    gen_notice = Column(String(256))  # av75：生成成功但需温和告知的中性提示（如合规剔除优化），与 last_error(失败/降级)分离
    # ---- 导播方案（2026-09-02，参考站 direct_plan 1:1）：整份 JSON 落一列 ----
    # 与参考站 expert 模式的 11 个自动化模块一一对应：
    #   timer_enabled/timer_interval/timer_sequential/timer_templates(类型化[{type:fixed|generated,text}])
    #   time_announce_* / idle_* / welcome_* / chat_*(含 chat_keywords/chat_blockwords) /
    #   like_* / follow_* / gift_* / dedup_interval / stale_threshold /
    #   skip_numeric_names / skip_star_names / manual_template / manual_quick_messages /
    #   module_priorities / module_queue_limits
    # 前端编辑器整份读写（参考站 savePlan 语义），保存时把 system_prompt(角色提示词)同步到 persona_prompt。
    direct_plan_json = Column(Text)  # NULL=尚未生成/仅智能向导；写入后为完整方案
    # ---- av96-3 商家/运营刷屏过滤名单（2026-09-11）----
    # 客户维护的「不是观众」的账号昵称（自家运营、供应商、助播等会反复刷规格/口播的号）。
    # 这些号发言照常落库展示，但不触发 AI 应答（省 LLM 费用、避免 AI 跟着复读）。
    # 存法容错：JSON 数组或换行/逗号分隔纯文本都认（parse_flood_names 解析）。
    # 另有一层自动兜底：同一昵称 60s 内发言 ≥8 条也会被判刷屏（无需配置）。
    flood_filter_names = Column(Text)
    # ---- 元数据 ----
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        # 一台 device 一份配置
        Index("ix_speech_config_device", "device_id", unique=True),
    )


class VoiceClone(Base):
    """声音复刻（2026-09-01，参考站 /voice-clones 1:1 克隆）

    客户录制/上传一段清晰语音 → AI 克隆相似声音 → 在「直播话术配置」第 2 步音色选择中使用。

    状态机：init(待训练) → training(训练中) → ready(可用)
    免费档配额 1 个（tier=free），后续可扩展付费档。

    后端字段 xiaozhi_clone_id 对接小智 AI 克隆生态；当前实现为 mock：
    上传训练后由后台线程延迟置 ready。
    """
    __tablename__ = "voice_clone"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    # ---- 音色命名（0/20 字）----
    label = Column(String(20), nullable=False)
    # ---- 等级：free（免费档）----
    tier = Column(String(16), default="free", nullable=False)
    # ---- 小智克隆生态 ID（当前 mock：训练完成后生成假 ID）----
    xiaozhi_clone_id = Column(String(64))
    # ---- 状态机：init(待训练) → training(训练中) → ready(可用) ----
    status = Column(String(16), default="init", nullable=False, index=True)
    # ---- 训练音频 ----
    audio_path = Column(String(256))  # data/voice_clones/{cid}/{ts}.{ext}
    audio_size = Column(Integer)  # 字节
    duration_ms = Column(Integer)  # 毫秒
    sample_rate = Column(Integer)  # 采样率，必须 >= 16000
    note = Column(String(128))  # 备注
    # ---- 元数据 ----
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_voice_clone_customer", "customer_id"),
    )


class ComputeCode(Base):
    """算力码（需求22，2026-09-04）：订阅天数卡

    管理后台生成 → 客户在设备管理页输入码激活 → 账号级算力到期时间顺延。
    计费=纯订阅天数（激活后 N 天内不限直播次数/时长，到期自动停用）。

    ⚠️ 需求29（2026-09-16）：加「每日限时」daily_hours。
    - 生成码时可设「每天最多播 N 小时」（0 = 不改变账号现有设置，避免误把已有上限解除）
    - 客户激活时写入 `Customer.daily_live_limit_hours`，之后按北京时间自然日累计时长
    - 当日累计到点 → 拦截开播 + 运行中强制停播（见 compute_power.daily_limit_state）
    """
    __tablename__ = "compute_code"

    id = Column(Integer, primary_key=True)
    code = Column(String(64), unique=True, nullable=False, index=True)  # XXXX-XXXX-XXXX-XXXX
    days = Column(Integer, nullable=False)  # 有效天数（10=10天卡 / 30=月卡 / 90=季卡 ...）
    # 每日限时小时数（需求29）：0=不改变账号现有设置；>0=激活时把账号每日上限设为该值
    daily_hours = Column(Integer, default=0, nullable=False)
    # 售价（分，2026-09-19 利润统计）：生成时填写或后台随时补填。
    # 收入口径：按「激活日」计入利润统计；0/未填 = 暂不定价，不计收入。
    price_cents = Column(Integer, default=0, nullable=False)
    status = Column(String(16), default="unused", nullable=False, index=True)  # unused=未激活 / activated=已激活 / void=已作废(后台删除)
    # ---- 激活信息（status=activated 时填写）----
    activated_customer_id = Column(Integer, ForeignKey("customer.id"), index=True)
    activated_at = Column(DateTime)  # 激活时间
    # 顺延前的旧到期（本次激活基于它 +days）；供后台显示"本次顺延到哪天"
    activated_prev_expires = Column(DateTime)
    expires_at = Column(DateTime)  # 本次激活后顺延到的到期时间
    # ---- 元数据 ----
    created_by = Column(Integer, index=True)  # admin.id
    remark = Column(String(128))  # 后台备注（如：客户购买10天卡）
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_compute_code_status_customer", "status", "activated_customer_id"),
    )


class ComputeCodeLog(Base):
    """算力码激活流水（需求22）：每次激活/作废留痕，支持追溯每码对账号的贡献与顺延明细"""
    __tablename__ = "compute_code_log"

    id = Column(Integer, primary_key=True)
    compute_code_id = Column(Integer, ForeignKey("compute_code.id"), index=True)
    code = Column(String(64), index=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), index=True)
    action = Column(String(16), nullable=False)  # activate / revoke
    days = Column(Integer)  # 本次生效天数
    prev_expires_at = Column(DateTime)  # 动作前账号到期
    new_expires_at = Column(DateTime)  # 动作后账号到期
    op_by = Column(Integer, index=True)  # 操作人：admin.id / customer.id
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class Product(Base):
    """商品库（2026-09-03，参考站商品库 1:1 语义）

    客户把「直播话术配置」专家模式里调好的一套完整参数（智能体 persona + 话术
    direct_plan + 模型 llm + 音色 voice）保存为一个「商品」模板预设。

    一个商品 = 一个真实可售商品（如"茶叶"），每台设备仍有自己一份实时配置
    （SpeechConfig），商品库是额外的模板预设集 —— **商品完全独立、绝不写任何
    device / speech_config**。

    商品命名取「直播话术配置」产品链接 product_links 第一项的 name。

    字段 = SpeechConfig 全集快照 + 商品标识 + 来源设备记录：
      - 基础向导：sales_mode / role_name / selling_points / product_links_json /
        after_sales / custom_after_sales / store_address / business_hours /
        local_packages_json / local_service_type / tone / voice_id
      - 专家三块：persona_prompt（智能体）/ direct_plan_json（话术方案）/
        llm_provider_id + llm_model（大模型）+ tts_voice（音色，冗余存便于独立）
      - 元数据：product_name / note / from_device_id / from_device_mac / created/updated
    """
    __tablename__ = "product_lib"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customer.id"), nullable=False, index=True)
    # ---- 商品标识 ----
    product_name = Column(String(128), nullable=False, index=True)  # 商品名 = product_links[0].name
    note = Column(String(256))  # 商品备注（客户自填）
    # ---- 来源设备（保存时记录，便于追溯；不反向写设备）----
    from_device_id = Column(Integer)  # device.id（快照来源）
    from_device_mac = Column(String(64))  # device.mac
    # ---- 完整快照：SpeechConfig 基础向导字段 ----
    sales_mode = Column(String(16), default="retail", nullable=False)
    role_name = Column(String(64))
    selling_points = Column(Text)
    product_links_json = Column(Text)  # 商品名取自其 [0].name
    after_sales = Column(String(32), default="seven_return_freight", nullable=False)
    custom_after_sales = Column(String(256))
    store_address = Column(String(256))
    business_hours = Column(String(128))
    local_packages_json = Column(Text)
    local_service_type = Column(String(32))
    tone = Column(String(16), default="passionate", nullable=False)
    # ---- 专家三块 ----
    persona_prompt = Column(Text)  # 智能体：system_prompt（角色提示词）
    direct_plan_json = Column(Text)  # 话术配置：整份 11 模块 plan JSON
    llm_provider_id = Column(Integer)  # 大模型供应商（device.llm_provider_id）
    llm_model = Column(String(64))  # 大模型型号（device.llm_model）
    voice_id = Column(String(128))  # 音色（tts_voices 的 name，供独立回填）
    tts_voice = Column(String(128))  # 冗余存 device.tts_voice（专家 model tab 选中态）
    # ---- 元数据 ----
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_product_customer_name", "customer_id", "product_name"),
    )
