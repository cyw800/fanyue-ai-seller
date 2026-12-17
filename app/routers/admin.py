"""代理/管理员后台"""
import urllib.parse
import asyncio
import io

from fastapi import APIRouter, Depends, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, desc, or_
from datetime import datetime, timedelta
import json
import logging
import uuid

from app.db import get_db
from app.models import (
    Admin, Customer, Device, ModelPricing, LLMOrder, RechargeOrder, WalletLog, AuditLog,
    LLMProvider, STTProvider, TTSProvider, DialogSession, DialogMessage,
    LiveDialogSession, LiveDialogMessage, Changelog, Announcement,
    ComputeCode, ComputeCodeLog,
)
from app.auth import (
    hash_password, verify_password, login_admin, logout,
    current_admin, admin_required, super_required,
    AGENT_MODULES, AGENT_TEMPLATES, agent_modules,
    parse_permissions, build_permissions,
)
from app.services import wallet
from app.services import health as health_svc
from app.services import compute_power as cp

router = APIRouter(prefix="/cyw800", tags=["admin"])

_log = logging.getLogger("admin.router")

# 设备状态中文映射
DEVICE_STATUS_ZH = {
    "pending": "待激活",
    "active": "在线",
    "bound": "已绑定",
    "frozen": "已冻结",
    "offline": "离线",
}
# 充值支付方式中文映射
PAY_METHOD_ZH = {
    "wxpay": "微信支付",
    "alipay": "支付宝",
    "manual": "管理员充值",
    "balance": "余额支付",
}
# 充值状态中文映射
PAY_STATUS_ZH = {
    "pending": "待支付",
    "paid": "充值成功",
    "refunded": "已退款",
    "closed": "已关闭",
    "failed": "充值失败",
}


# ---------- 登录登出 ----------

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_admin(request):
        return RedirectResponse("/cyw800/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "admin/login.html", {"request": request}
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    uname = (username or "").strip()
    a: Admin | None = db.query(Admin).filter_by(username=uname).first()

    # av105 隐私口径：页面一律只回「账号或密码错误」——
    # 不区分「未注册 / 已停用 / 密码错」（防账号枚举），
    # 也不暴露账号角色与其它入口路径（防扫后台）。
    # 真实失败原因只写服务端日志，排障走 docker logs。
    if not a or not a.is_active or not verify_password(password, a.password_hash):
        _log.warning(
            "admin login fail: username=%r reason=%s",
            uname,
            "not_found" if not a else ("inactive" if not a.is_active else "bad_password"),
        )
        return request.app.state.templates.TemplateResponse(
            request, "admin/login.html",
            {"request": request, "error": "账号或密码错误", "username": uname},
            status_code=401,
        )
    a.last_login_at = datetime.utcnow()
    db.add(AuditLog(actor_type="admin", actor_id=a.id, action="login",
                    ip=request.client.host if request.client else None))
    db.commit()
    login_admin(request, a.id, a.username, a.role)
    return RedirectResponse("/cyw800/", status_code=302)


@router.get("/logout")
def logout_view(request: Request):
    logout(request)
    return RedirectResponse("/cyw800/login", status_code=302)


# ---------- Dashboard ----------

@router.get("/", response_class=HTMLResponse)
@admin_required
def dashboard(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    # 统计
    device_count = db.query(func.count(Device.id)).scalar() or 0
    device_bound = db.query(func.count(Device.id)).filter(Device.customer_id.isnot(None)).scalar() or 0
    device_active = db.query(func.count(Device.id)).filter(Device.status == "active").scalar() or 0
    customer_count = db.query(func.count(Customer.id)).scalar() or 0
    model_count = db.query(func.count(ModelPricing.id)).filter(ModelPricing.enabled == True).scalar() or 0

    # 今日充值 + 今日消费
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today_recharge = db.query(func.coalesce(func.sum(RechargeOrder.amount_cents), 0)) \
        .filter(RechargeOrder.pay_status == "paid", RechargeOrder.paid_at >= today_start).scalar() or 0
    today_consume = db.query(func.coalesce(func.sum(LLMOrder.amount_cents), 0)) \
        .filter(LLMOrder.created_at >= today_start).scalar() or 0

    # 最近 7 天消费（用于概览卡片）
    since7 = datetime.utcnow() - timedelta(days=7)
    week_consume = db.query(func.coalesce(func.sum(LLMOrder.amount_cents), 0)) \
        .filter(LLMOrder.created_at >= since7).scalar() or 0

    return request.app.state.templates.TemplateResponse(
        request, "admin/dashboard.html", {
            "request": request, "me": me,
            "stats": {
                "device_count": device_count,
                "device_bound": device_bound,
                "device_active": device_active,
                "customer_count": customer_count,
                "model_count": model_count,
                "today_recharge": today_recharge,
                "today_consume": today_consume,
                "week_consume": week_consume,
            },
        },
    )


# ---------- 设备管理 ----------

@router.get("/devices", response_class=HTMLResponse)
@admin_required
def devices_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    # ID 从小到大排序
    devices = db.query(Device).order_by(Device.id.asc()).limit(500).all()
    # 在线判断：last_seen_at 5 分钟内视为在线（配合状态中文显示）
    now = datetime.utcnow()
    rows = []
    for d in devices:
        online = bool(d.last_seen_at and (now - d.last_seen_at).total_seconds() < 300)
        rows.append({
            "obj": d,
            "status_zh": "在线" if online else DEVICE_STATUS_ZH.get(d.status, d.status),
            "online": online,
        })
    return request.app.state.templates.TemplateResponse(
        request, "admin/devices.html", {"request": request, "me": me, "rows": rows},
    )


# ---------- 客户管理 ----------

@router.get("/customers", response_class=HTMLResponse)
@admin_required
def customers_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    customers = db.query(Customer).order_by(desc(Customer.id)).limit(200).all()
    return request.app.state.templates.TemplateResponse(
        request, "admin/customers.html",
        {"request": request, "me": me, "customers": customers,
         "now": datetime.utcnow()},
    )


@router.post("/customers/{cid}/daily-limit")
@admin_required
def customer_set_daily_limit(
    request: Request,
    cid: int,
    daily_limit_hours: int = Form(0),
    db: Session = Depends(get_db),
):
    """需求29：直接设置某客户的每日直播限时（**不改**天数有效期）。

    为什么需要这个独立入口：算力码上的 daily_hours 只在「激活那一刻」写入账号，
    客户已经在跑的账号要调限时，不能靠再发一张码 —— 那会顺带把天数有效期延长。
    0 = 不限时；1~24 = 每天最多可播小时数。
    """
    me = current_admin(request)
    if daily_limit_hours < 0 or daily_limit_hours > 24:
        raise HTTPException(400, "每日限时必须是 0~24 小时")
    c: Customer | None = db.query(Customer).filter_by(id=cid).first()
    if not c:
        raise HTTPException(404, "customer not found")
    old = int(getattr(c, "daily_live_limit_hours", 0) or 0)
    c.daily_live_limit_hours = int(daily_limit_hours)
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="admin_set_daily_limit",
                    target=str(cid), detail=f"phone={c.phone} {old}h->{daily_limit_hours}h",
                    ip=request.client.host if request.client else None))
    db.commit()
    _log.info(f"[req29] admin={me['id']} 设置客户 {cid} 每日限时 {old}h -> {daily_limit_hours}h")
    return RedirectResponse("/cyw800/customers", status_code=302)


@router.post("/customers/{cid}/reset-password")
@admin_required
def customer_reset_password(
    request: Request,
    cid: int,
    new_password: str = Form(...),
    db: Session = Depends(get_db),
):
    """超管直接重置客户密码（不依赖邮件，找回密码兜底用）"""
    me = current_admin(request)
    if len(new_password) < 6:
        return request.app.state.templates.TemplateResponse(
            request, "admin/customers.html",
            {"request": request, "me": me, "customers": db.query(Customer).order_by(desc(Customer.id)).limit(200).all(),
             "now": datetime.utcnow(),
             "error": f"客户 id={cid} 密码至少 6 位"},
            status_code=400,
        )
    c: Customer | None = db.query(Customer).filter_by(id=cid).first()
    if not c:
        raise HTTPException(404, "customer not found")
    c.password_hash = hash_password(new_password)
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="admin_reset_customer_password",
                    target=str(cid), detail=f"phone={c.phone}",
                    ip=request.client.host if request.client else None))
    db.commit()
    # 改完密码后跳到"显示新密码"页面（admin 一次看到明文，找回密码兜底用）
    return RedirectResponse(
        f"/cyw800/customers/{cid}/reset-done?new_password=" + urllib.parse.quote(new_password),
        status_code=302,
    )


@router.get("/customers/{cid}/reset-done", response_class=HTMLResponse)
@admin_required
def customer_reset_done(
    request: Request,
    cid: int,
    new_password: str = "",
    db: Session = Depends(get_db),
):
    """改完密码后展示新密码给 admin 一次（之后只走忘记密码流程）"""
    me = current_admin(request)
    c: Customer | None = db.query(Customer).filter_by(id=cid).first()
    return request.app.state.templates.TemplateResponse(
        request, "admin/customer_reset_done.html",
        {
            "request": request,
            "me": me,
            "customer": c,
            "new_password": new_password,
        },
    )


@router.post("/customers/{cid}/toggle-active")
@admin_required
def customer_toggle_active(
    request: Request,
    cid: int,
    db: Session = Depends(get_db),
):
    """停用/启用客户"""
    me = current_admin(request)
    c: Customer | None = db.query(Customer).filter_by(id=cid).first()
    if not c:
        raise HTTPException(404, "customer not found")
    c.is_active = not c.is_active
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="toggle_customer_active",
                    target=str(cid), detail=f"new={c.is_active}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/cyw800/customers", status_code=302)


@router.post("/customers/{cid}/recharge")
@admin_required
def customer_recharge(
    request: Request,
    cid: int,
    amount_yuan: float = Form(...),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    """超管直接给客户充值（按元）。立即到账：balance_cents += amount*100 + 记 paid RechargeOrder。"""
    me = current_admin(request)
    c: Customer | None = db.query(Customer).filter_by(id=cid).first()
    if not c:
        raise HTTPException(404, "customer not found")
    if amount_yuan <= 0 or amount_yuan > 100000:
        return request.app.state.templates.TemplateResponse(
            request, "admin/customers.html",
            {"request": request, "me": me,
             "customers": db.query(Customer).order_by(desc(Customer.id)).limit(200).all(),
             "now": datetime.utcnow(),
             "error": f"充值金额需在 0-100000 元之间"},
            status_code=400,
        )
    amount_cents = int(round(amount_yuan * 100))
    # 加款（事务+流水）
    new_balance = wallet.add_balance(db, cid, amount_cents, type_="recharge", note=note.strip() or None)
    # 记一笔已到账充值订单（供后台/客户流水展示）
    order_id = "ADMIN" + uuid.uuid4().hex[:20]
    db.add(RechargeOrder(
        order_id=order_id, customer_id=cid, amount_cents=amount_cents,
        pay_method="manual", pay_status="paid", paid_at=datetime.utcnow(),
        note=(note.strip() or None) or "管理员后台充值",
    ))
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="admin_recharge_customer",
                    target=str(cid), detail=f"phone={c.phone} amount={amount_cents}cents",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse(f"/cyw800/customers?ok=recharge&cid={cid}&amount={amount_yuan}", status_code=302)


# ---------- 模型定价 ----------

# 价格单位：分 / 1000 token（最小扣款 1 分）
# 一个模型只在 model_pricing 里出现一次。AI 服务菜单（LLM Provider）的 model_name 变化时
# 通过 sync_models_to_pricing 自动把新增的 model 拉进定价表（已存在则跳过，删除 provider 不会删定价）。

def sync_models_to_pricing(db: Session, models, *, source: str = "manual",
                          enabled_default: bool = False,
                          provider_type: str = "llm"):
    """把模型列表 upsert 到 model_pricing 表。

    - models：可迭代的 str（model_name）或 dict（{model_name, display_name, note}）
    - provider_type: "llm" / "stt" / "tts" —— 2026-08-30 起 model_name 按 (provider_type, model_name) 复合唯一
    - 已存在（按 (provider_type, model_name) 唯一）→ 跳过（保留管理员已设置的价格）
    - 不存在 → 新增，价格默认 0/0、enabled=False（强制管理员定价后才能用）
    返回 dict：{"added": [..], "skipped": [..], "total": n}
    """
    ptype = (provider_type or "llm").lower()
    if ptype not in ("llm", "stt", "tts"):
        ptype = "llm"
    added: list[str] = []
    skipped: list[str] = []
    for m in models or []:
        if isinstance(m, dict):
            name = (m.get("model_name") or "").strip()
            display = (m.get("display_name") or "").strip() or None
            note = (m.get("note") or "").strip() or None
        else:
            name = (m or "").strip()
            display = None
            note = None
        if not name:
            continue
        existing = db.query(ModelPricing).filter_by(
            provider_type=ptype, model_name=name,
        ).first()
        if existing:
            skipped.append(name)
            continue
        p = ModelPricing(
            provider_type=ptype,
            model_name=name,
            display_name=display,
            input_price_cents=0,
            output_price_cents=0,
            enabled=enabled_default,
            note=note or f"由 {source} 自动同步",
        )
        db.add(p)
        added.append(name)
    if added:
        db.flush()
    return {"added": added, "skipped": skipped, "total": len(added) + len(skipped)}


@router.get("/pricing", response_class=HTMLResponse)
@admin_required
def pricing_list(request: Request, type: str = "all", db: Session = Depends(get_db)):
    me = current_admin(request)
    q = db.query(ModelPricing)
    if type in ("llm", "stt", "tts"):
        q = q.filter(ModelPricing.provider_type == type)
    pricings = q.order_by(ModelPricing.provider_type.asc(), ModelPricing.id.asc()).all()
    # 给每个 model 标注类型中文
    type_zh = {"llm": "LLM（大模型）", "stt": "STT（语音识别）", "tts": "TTS（语音合成）"}
    rows = [{"obj": p, "type_zh": type_zh.get(p.provider_type, p.provider_type or "—")} for p in pricings]
    return request.app.state.templates.TemplateResponse(
        request, "admin/pricing.html",
        {"request": request, "me": me, "rows": rows, "filter_type": type},
    )


@router.post("/pricing/sync")
@admin_required
async def pricing_sync(request: Request, db: Session = Depends(get_db)):
    """把三 provider 当前启用的所有 model_name 同步到模型定价。

    请求体（JSON）：{"source": "auto" | "manual", "type": "llm" | "stt" | "tts" | "all"（默认 all）}
    返回 JSON：{"ok": true, "type": "...", "added": [...], "skipped": [...], "total": n}
    """
    from fastapi.responses import JSONResponse
    try:
        body = await request.json()
    except Exception:
        body = {}
    source = (body or {}).get("source") or "manual"
    ptype_filter = (body or {}).get("type") or "all"

    # 收集每个类型 enabled provider 的 model_name（不重复）
    summary: dict[str, dict] = {}
    if ptype_filter in ("all", "llm"):
        items: list[str] = []
        seen: set[str] = set()
        for prov in db.query(LLMProvider).filter(LLMProvider.enabled == True).all():  # noqa: E712
            if prov.model_name and prov.model_name not in seen:
                seen.add(prov.model_name)
                items.append(prov.model_name)
        res = sync_models_to_pricing(db, items, source=source, enabled_default=False, provider_type="llm")
        summary["llm"] = res
    if ptype_filter in ("all", "stt"):
        items = []
        seen = set()
        for prov in db.query(STTProvider).filter(STTProvider.enabled == True).all():  # noqa: E712
            if prov.model_name and prov.model_name not in seen:
                seen.add(prov.model_name)
                items.append(prov.model_name)
        res = sync_models_to_pricing(db, items, source=source, enabled_default=False, provider_type="stt")
        summary["stt"] = res
    if ptype_filter in ("all", "tts"):
        items = []
        seen = set()
        for prov in db.query(TTSProvider).filter(TTSProvider.enabled == True).all():  # noqa: E712
            if prov.model_name and prov.model_name not in seen:
                seen.add(prov.model_name)
                items.append(prov.model_name)
        res = sync_models_to_pricing(db, items, source=source, enabled_default=False, provider_type="tts")
        summary["tts"] = res

    total_added = sum(s["added"] and len(s["added"]) or 0 for s in summary.values())
    if total_added:
        targets = ",".join(",".join(s["added"]) for s in summary.values() if s["added"])
        db.add(AuditLog(
            actor_type="admin", actor_id=current_admin(request)["id"],
            action="pricing_sync", target=targets,
            detail=f"source={source} type={ptype_filter} added={total_added}",
            ip=request.client.host if request.client else None,
        ))
    db.commit()
    return JSONResponse({"ok": True, "type": ptype_filter, "summary": summary, "added_total": total_added})


@router.post("/pricing/{pid}")
@admin_required
def pricing_update(
    pid: int,
    request: Request,
    input_price_cents: int = Form(...),
    output_price_cents: int = Form(...),
    enabled: str = Form("off"),
    db: Session = Depends(get_db),
):
    p: ModelPricing | None = db.query(ModelPricing).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "model not found")
    p.input_price_cents = input_price_cents
    p.output_price_cents = output_price_cents
    p.enabled = (enabled == "on")
    p.updated_at = datetime.utcnow()
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="price_change", target=p.model_name,
        detail=f"in={input_price_cents} out={output_price_cents} en={p.enabled}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    # 保持当前 type 过滤
    redirect = f"/cyw800/pricing?type={p.provider_type}" if p.provider_type else "/cyw800/pricing"
    return RedirectResponse(redirect, status_code=302)


# ============================================================
# 更新日志（2026-08-30 新增）
# ============================================================
# admin 在「AI 服务」下挂的菜单维护（增/改/删/置顶/草稿）
# 客户中心 /client/changelog 公开页 + 首页「最近更新」卡片可见
# ============================================================

# Markdown 白名单（防 XSS）：只允许这些标签和属性
_MD_CATEGORY_ZH = {"release": "新功能", "fix": "问题修复", "breaking": "重要变更"}


def render_markdown(md: str) -> str:
    """公共：极简 Markdown 渲染（白名单 + html.escape 防 XSS）"""
    import html as _html
    import re

    if not md:
        return ""
    text = md.replace("\r\n", "\n")

    # 1) 抽出代码块（保留内容不转义）
    code_blocks: list[str] = []
    def _save_code(m):
        code_blocks.append(_html.escape(m.group(1)))
        return f"\u0000CODE{len(code_blocks)-1}\u0000"
    text = re.sub(r"```([\s\S]*?)```", _save_code, text)

    # 2) 转义剩余 HTML
    text = _html.escape(text)

    # 3) 还原代码块
    for i, c in enumerate(code_blocks):
        text = text.replace(f"\u0000CODE{i}\u0000", f"<pre><code>{c}</code></pre>")

    # 4) 标题
    text = re.sub(r"^### (.+)$", r"<h3>\1</h3>", text, flags=re.MULTILINE)
    text = re.sub(r"^## (.+)$", r"<h2>\1</h2>", text, flags=re.MULTILINE)
    text = re.sub(r"^# (.+)$", r"<h1>\1</h1>", text, flags=re.MULTILINE)

    # 5) 引用
    text = re.sub(r"^&gt; (.+)$", r"<blockquote>\1</blockquote>", text, flags=re.MULTILINE)

    # 6) 水平线
    text = re.sub(r"^---+$", "<hr>", text, flags=re.MULTILINE)

    # 7) 无序列表
    lines = text.split("\n")
    out: list[str] = []
    in_ul = False
    for ln in lines:
        m = re.match(r"^- (.+)$", ln)
        if m:
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{m.group(1)}</li>")
        else:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append(ln)
    if in_ul:
        out.append("</ul>")
    text = "\n".join(out)

    # 8) 行内：链接（外链强制 noopener）
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^)]+)\)",
        lambda m: f'<a href="{m.group(2)}" target="_blank" rel="noopener">{m.group(1)}</a>',
        text,
    )
    # 9) 行内：加粗 / 斜体 / 行内代码
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)

    # 10) 段落
    paragraphs = re.split(r"\n{2,}", text)
    rendered: list[str] = []
    for p in paragraphs:
        p = p.strip()
        if not p:
            continue
        if p.startswith("<") and (p.startswith("<h") or p.startswith("<ul") or p.startswith("<ol")
                                  or p.startswith("<blockquote") or p.startswith("<pre")
                                  or p.startswith("<hr")):
            rendered.append(p)
        else:
            p = p.replace("\n", "<br>")
            rendered.append(f"<p>{p}</p>")
    return "\n".join(rendered)


@router.get("/changelog", response_class=HTMLResponse)
@admin_required
def changelog_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    items = db.query(Changelog).order_by(
        Changelog.is_pinned.desc(), Changelog.released_at.desc(), Changelog.id.desc()
    ).all()
    return request.app.state.templates.TemplateResponse(
        request, "admin/changelog.html",
        {"request": request, "me": me, "items": items,
         "category_zh": _MD_CATEGORY_ZH},
    )


@router.post("/changelog/new")
@admin_required
def changelog_new(
    request: Request,
    version: str = Form(...),
    title: str = Form(...),
    content: str = Form(...),
    category: str = Form("release"),
    is_pinned: str = Form("off"),
    is_published: str = Form("on"),
    released_at: str = Form(""),
    db: Session = Depends(get_db),
):
    cat = category if category in _MD_CATEGORY_ZH else "release"
    rel_at = datetime.utcnow()
    if released_at.strip():
        try:
            rel_at = datetime.strptime(released_at.strip(), "%Y-%m-%d %H:%M")
        except Exception:
            try:
                rel_at = datetime.strptime(released_at.strip(), "%Y-%m-%d")
            except Exception:
                pass
    item = Changelog(
        version=version.strip(),
        title=title.strip(),
        content=content,
        category=cat,
        is_pinned=(is_pinned == "on"),
        is_published=(is_published == "on"),
        released_at=rel_at,
    )
    db.add(item)
    db.flush()
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="changelog_add", target=item.version,
        detail=f"title={title} cat={cat} published={item.is_published}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/changelog", status_code=302)


@router.post("/changelog/{cid}")
@admin_required
def changelog_update(
    cid: int,
    request: Request,
    version: str = Form(...),
    title: str = Form(...),
    content: str = Form(...),
    category: str = Form("release"),
    is_pinned: str = Form("off"),
    is_published: str = Form("on"),
    released_at: str = Form(""),
    db: Session = Depends(get_db),
):
    item: Changelog | None = db.query(Changelog).filter_by(id=cid).first()
    if not item:
        raise HTTPException(404, "not found")
    item.version = version.strip()
    item.title = title.strip()
    item.content = content
    item.category = category if category in _MD_CATEGORY_ZH else "release"
    item.is_pinned = (is_pinned == "on")
    item.is_published = (is_published == "on")
    if released_at.strip():
        try:
            item.released_at = datetime.strptime(released_at.strip(), "%Y-%m-%d %H:%M")
        except Exception:
            try:
                item.released_at = datetime.strptime(released_at.strip(), "%Y-%m-%d")
            except Exception:
                pass
    item.updated_at = datetime.utcnow()
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="changelog_update", target=item.version,
        detail=f"title={title} cat={item.category} pinned={item.is_pinned} pub={item.is_published}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/changelog", status_code=302)


@router.post("/changelog/{cid}/pin")
@admin_required
def changelog_pin(cid: int, request: Request, db: Session = Depends(get_db)):
    """置顶/取消置顶（JSON）"""
    from fastapi.responses import JSONResponse
    item = db.query(Changelog).filter_by(id=cid).first()
    if not item:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    item.is_pinned = not item.is_pinned
    item.updated_at = datetime.utcnow()
    db.commit()
    return JSONResponse({"ok": True, "is_pinned": item.is_pinned})


@router.post("/changelog/{cid}/delete")
@admin_required
def changelog_delete(cid: int, request: Request, db: Session = Depends(get_db)):
    item = db.query(Changelog).filter_by(id=cid).first()
    if not item:
        raise HTTPException(404, "not found")
    ver = item.version
    db.delete(item)
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="changelog_delete", target=ver, detail="",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/changelog", status_code=302)


# ---------- 需求28（2026-09-16）：系统公告（面向客户，客户端首页横幅展示） ----------
# 与「更新日志」changelog 的分工：changelog 是内部版本记录（客户端已下线展示），
# 公告是面向客户的运营通知 —— 发布后同步出现在客户中心后台首页顶部。
# ⚠️ 路由顺序：/announcements/new 必须注册在 /announcements/{aid} 之前，
#    否则 "new" 会被当成 aid 去解析 int 而报 422。

_ANN_LEVEL_ZH = {"info": "普通", "warning": "重要", "success": "喜报"}


@router.get("/announcements", response_class=HTMLResponse)
@admin_required
def announcements_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    items = db.query(Announcement).order_by(
        Announcement.is_pinned.desc(), Announcement.published_at.desc(), Announcement.id.desc()
    ).all()
    return request.app.state.templates.TemplateResponse(
        request, "admin/announcements.html",
        {"request": request, "me": me, "items": items,
         "level_zh": _ANN_LEVEL_ZH,
         "published_count": sum(1 for i in items if i.is_published),
         "draft_count": sum(1 for i in items if not i.is_published)},
    )


@router.post("/announcements/new")
@admin_required
def announcement_new(
    request: Request,
    title: str = Form(...),
    content: str = Form(...),
    level: str = Form("info"),
    is_pinned: str = Form("off"),
    is_published: str = Form("on"),
    db: Session = Depends(get_db),
):
    lv = level if level in _ANN_LEVEL_ZH else "info"
    if not title.strip() or not content.strip():
        raise HTTPException(400, "标题和内容不能为空")
    item = Announcement(
        title=title.strip(),
        content=content,
        level=lv,
        is_pinned=(is_pinned == "on"),
        is_published=(is_published == "on"),
        published_at=datetime.utcnow(),
        created_by=current_admin(request)["id"],
    )
    db.add(item)
    db.flush()
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="announcement_add", target=str(item.id),
        detail=f"title={title} level={lv} published={item.is_published}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    _log.info(f"[announcement] admin={current_admin(request)['id']} 新增公告 id={item.id} "
              f"published={item.is_published}")
    return RedirectResponse("/cyw800/announcements", status_code=302)


@router.post("/announcements/{aid}/publish")
@admin_required
def announcement_toggle_publish(aid: int, request: Request, db: Session = Depends(get_db)):
    """上架/下架一键切换（列表页直接点，不必进编辑页）。"""
    item = db.query(Announcement).filter_by(id=aid).first()
    if not item:
        raise HTTPException(404, "not found")
    item.is_published = not bool(item.is_published)
    if item.is_published:
        # 重新发布：刷新发布时间，让客户端看到的是"刚发的"
        item.published_at = datetime.utcnow()
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="announcement_publish", target=str(item.id),
        detail=f"published={item.is_published}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/announcements", status_code=302)


@router.post("/announcements/{aid}/delete")
@admin_required
def announcement_delete(aid: int, request: Request, db: Session = Depends(get_db)):
    item = db.query(Announcement).filter_by(id=aid).first()
    if not item:
        raise HTTPException(404, "not found")
    t = item.title
    db.delete(item)
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="announcement_delete", target=t, detail="",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/announcements", status_code=302)


@router.post("/announcements/{aid}")
@admin_required
def announcement_update(
    aid: int,
    request: Request,
    title: str = Form(...),
    content: str = Form(...),
    level: str = Form("info"),
    is_pinned: str = Form("off"),
    is_published: str = Form("on"),
    db: Session = Depends(get_db),
):
    item: Announcement | None = db.query(Announcement).filter_by(id=aid).first()
    if not item:
        raise HTTPException(404, "not found")
    lv = level if level in _ANN_LEVEL_ZH else "info"
    if not title.strip() or not content.strip():
        raise HTTPException(400, "标题和内容不能为空")
    was_published = bool(item.is_published)
    now_published = (is_published == "on")
    item.title = title.strip()
    item.content = content
    item.level = lv
    item.is_pinned = (is_pinned == "on")
    item.is_published = now_published
    # 草稿→发布：刷新发布时间（否则客户端显示的是"编辑草稿那天"的日期）
    if now_published and not was_published:
        item.published_at = datetime.utcnow()
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="announcement_update", target=str(item.id),
        detail=f"title={title} level={lv} published={now_published}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/announcements", status_code=302)


# ---------- 充值/订单（2026-08-29：订单+用量合并为「消费统计」） ----------

@router.get("/recharges", response_class=HTMLResponse)
@admin_required
def recharges_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    recharges = db.query(RechargeOrder).order_by(desc(RechargeOrder.id)).limit(200).all()
    # 客户显示手机号；支付方式/状态显示中文
    cust_ids = {r.customer_id for r in recharges}
    cust_map = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all()} if cust_ids else {}
    rows = []
    for r in recharges:
        c = cust_map.get(r.customer_id)
        rows.append({
            "obj": r,
            "phone": c.phone if c else f"#{r.customer_id}",
            "method_zh": PAY_METHOD_ZH.get(r.pay_method, r.pay_method),
            "status_zh": PAY_STATUS_ZH.get(r.pay_status, r.pay_status),
        })
    return request.app.state.templates.TemplateResponse(
        request, "admin/recharges.html", {"request": request, "me": me, "rows": rows},
    )


@router.get("/usage", response_class=HTMLResponse)
@admin_required
def usage_page(request: Request, days: int = 7, db: Session = Depends(get_db)):
    """消费统计（原订单+用量合并）：只看每个客户每天的扣费总和，客户显示手机号"""
    me = current_admin(request)
    since = datetime.utcnow() - timedelta(days=days)
    from sqlalchemy import cast, Date
    rows_q = (
        db.query(
            func.strftime("%Y-%m-%d", LLMOrder.created_at).label("day"),
            LLMOrder.customer_id.label("cid"),
            func.count(LLMOrder.id).label("cnt"),
            func.coalesce(func.sum(LLMOrder.total_tokens), 0).label("tokens"),
            func.coalesce(func.sum(LLMOrder.amount_cents), 0).label("amount"),
        )
        .filter(LLMOrder.created_at >= since)
        .group_by(func.strftime("%Y-%m-%d", LLMOrder.created_at), LLMOrder.customer_id)
        .order_by(desc("day"), desc("amount"))
        .limit(500)
        .all()
    )
    cust_ids = {r.cid for r in rows_q}
    cust_map = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all()} if cust_ids else {}
    daily_rows = [
        {
            "day": str(r.day),
            "phone": cust_map[r.cid].phone if r.cid in cust_map else f"#{r.cid}",
            "cnt": int(r.cnt),
            "tokens": int(r.tokens),
            "amount_cents": int(r.amount),
        }
        for r in rows_q
    ]
    # 合计
    total_amount = sum(r["amount_cents"] for r in daily_rows)
    total_tokens = sum(r["tokens"] for r in daily_rows)
    total_cnt = sum(r["cnt"] for r in daily_rows)
    return request.app.state.templates.TemplateResponse(
        request, "admin/usage.html",
        {"request": request, "daily_rows": daily_rows, "days": days,
         "total_amount_cents": total_amount, "total_tokens": total_tokens, "total_cnt": total_cnt,
         "me": me},
    )


# ============================================================
# AI 服务 Provider 配置（LLM / STT / TTS）
# ============================================================
# 一个 provider = 一个外部 AI 服务（如 DeepSeek、阿里云一句话、edge-tts）
# priority 越小越优先，调用时按 priority 选第一个 enabled 的
# ============================================================

def _render_provider_list(request, me, providers, kind: str, page: str):
    return request.app.state.templates.TemplateResponse(
        request, f"admin/{page}.html",
        {"request": request, "me": me, "providers": providers, "kind": kind},
    )


# ---------- LLM Provider ----------

# LLM 厂商预设（2026-08-29：四大厂商，选厂商 → 一键填表 → 拉模型）
# 种子同款配置在 main.py lifespan 里（同名忽略，没有就新增，enabled=False）
LLM_PROVIDER_PRESETS = {
    "DeepSeek": {
        "label": "DeepSeek（深度求索）",
        "kind": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "priority": 10,
        "note": "中文好、价格低。Key 在 platform.deepseek.com 申请",
        "models": {
            "deepseek-v4-flash": "V4 Flash · 快、便宜（非思考）",
            "deepseek-v4-pro": "V4 Pro · 深度思考",
        },
    },
    "通义千问": {
        "label": "通义千问（阿里云百炼）",
        "kind": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "priority": 20,
        "note": "阿里云 DashScope OpenAI 兼容模式。Key 在 bailian.console.aliyun.com 申请",
        "models": {
            "qwen3.8-max": "旗舰 · 最强",
            "qwen3.7-max": "上一代旗舰",
            "qwen3-max": "Max",
            "qwen3.7-plus": "均衡 · 性价比",
            "qwen-plus": "Plus",
            "qwen3.7-flash": "Flash · 快",
            "qwen-flash": "Flash · 快、便宜",
            "qwen-long": "长文本",
            "qwen-turbo": "Turbo · 最快",
        },
    },
    "智谱GLM": {
        "label": "智谱 AI（GLM 系列）",
        "kind": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "priority": 30,
        "note": "glm-4.5-flash / glm-4-flash 免费。Key 在 open.bigmodel.cn 申请",
        "models": {
            "glm-5": "旗舰",
            "glm-4.7": "新一代",
            "glm-4.7-flash": "新一代 · 快",
            "glm-4.5": "上一代",
            "glm-4.5-air": "轻量",
            "glm-4.5-flash": "免费",
            "glm-4-plus": "老旗舰",
            "glm-4-flash": "免费",
        },
    },
    "豆包": {
        "label": "豆包（火山方舟）",
        "kind": "openai",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "priority": 40,
        "note": "火山方舟 Ark。API Key 鉴权可直接填 Model ID；Key 在 console.volcengine.com/ark 申请",
        "models": {
            "doubao-seed-evolving": "Seed 自进化版",
            "doubao-seed-2-1-pro-260628": "Seed 2.1 Pro",
            "doubao-seed-2-1-turbo-260628": "Seed 2.1 Turbo · 快",
        },
    },
}


@router.get("/llm-providers", response_class=HTMLResponse)
@admin_required
def llm_providers_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    providers = db.query(LLMProvider).order_by(LLMProvider.priority.asc(), LLMProvider.id.asc()).all()
    return request.app.state.templates.TemplateResponse(
        request, "admin/llm_providers.html",
        {"request": request, "me": me, "providers": providers, "kind": "LLM",
         "llm_presets": LLM_PROVIDER_PRESETS,
         "presets_json": json.dumps(
             [
                 {"name": name, "kind": pre["kind"], "base_url": pre["base_url"],
                  "model": (list(pre["models"].keys()) or [""])[0],
                  "priority": pre["priority"], "note": pre["note"],
                  "models": pre["models"]}
                 for name, pre in LLM_PROVIDER_PRESETS.items()
             ],
             ensure_ascii=False,
         )},
    )


@router.get("/llm-providers/{pid}/models")
@admin_required
def llm_providers_models(pid: int, request: Request, db: Session = Depends(get_db)):
    """拉取该 provider 的模型列表（OpenAI 兼容 GET {base_url}/models）

    返回 {"ok": True, "models": ["id", ...]}；失败抛 HTTPException(detail=原因)。
    """
    import requests as _rq
    from fastapi.responses import JSONResponse

    p = db.query(LLMProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "provider 不存在")
    key = (p.api_key or "").strip()
    if not key or "请配置" in key:
        raise HTTPException(400, "请先展开该行「完整字段」填写 API Key 再拉取")
    url = p.base_url.rstrip("/") + "/models"
    try:
        resp = _rq.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=15)
    except Exception as e:
        raise HTTPException(502, f"请求失败：{str(e)[:200]}")
    if resp.status_code != 200:
        raise HTTPException(502, f"HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
    except Exception:
        raise HTTPException(502, "返回内容不是 JSON")
    models = [m.get("id") for m in (data.get("data") or [])
              if isinstance(m, dict) and m.get("id")]
    return JSONResponse({"ok": True, "models": models, "source": "api"})


@router.post("/llm-providers/fetch-models")
@admin_required
async def llm_providers_fetch_models(
    request: Request,
    base_url: str = Form(...),
    api_key: str = Form(...),
):
    """后端代理拉模型列表（表单里还没保存的 base_url + api_key）。

    浏览器直连厂商会被 CORS 拦，必须走服务端。
    """
    import requests as _rq
    from fastapi.responses import JSONResponse

    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    if not base or not key:
        raise HTTPException(400, "base_url 和 api_key 都不能为空")
    try:
        resp = await asyncio.to_thread(
            _rq.get, base + "/models",
            headers={"Authorization": f"Bearer {key}"}, timeout=15,
        )
    except Exception as e:
        raise HTTPException(502, f"请求失败：{str(e)[:200]}")
    if resp.status_code != 200:
        raise HTTPException(502, f"HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
    except Exception:
        raise HTTPException(502, "返回内容不是 JSON")
    models = [m.get("id") for m in (data.get("data") or [])
              if isinstance(m, dict) and m.get("id")]
    return JSONResponse({"ok": True, "models": models, "source": "api"})


@router.post("/llm-providers/new")
@admin_required
def llm_providers_new(
    request: Request,
    name: str = Form(...),
    provider_kind: str = Form("openai"),
    base_url: str = Form(...),
    api_key: str = Form(...),
    model_name: str = Form(...),
    priority: int = Form(100),
    enabled: str = Form("on"),
    extra_config: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p = LLMProvider(
        name=name.strip(),
        provider_kind=provider_kind,
        base_url=base_url.strip(),
        api_key=api_key.strip(),
        model_name=model_name.strip(),
        priority=priority,
        enabled=(enabled == "on"),
        extra_config=extra_config.strip() or None,
        note=note.strip() or None,
    )
    db.add(p)
    db.flush()
    # 新增 provider 后自动把它的 model_name 同步到定价表（仅 enabled，避免把未启用的脏数据带过去）
    if p.enabled and p.model_name:
        sync_models_to_pricing(db, [p.model_name], source=f"llm_provider:{p.name}", enabled_default=False, provider_type="llm")
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="llm_provider_add", target=name,
        detail=f"kind={provider_kind} base={base_url} model={model_name} prio={priority}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/llm-providers", status_code=302)


@router.post("/llm-providers/{pid}")
@admin_required
def llm_providers_update(
    pid: int, request: Request,
    name: str = Form(...),
    provider_kind: str = Form("openai"),
    base_url: str = Form(...),
    api_key: str = Form(...),
    model_name: str = Form(...),
    priority: int = Form(100),
    enabled: str = Form("off"),
    extra_config: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p = db.query(LLMProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "not found")
    p.name = name.strip()
    p.provider_kind = provider_kind
    p.base_url = base_url.strip()
    p.api_key = api_key.strip()
    p.model_name = model_name.strip()
    p.priority = priority
    p.enabled = (enabled == "on")
    p.extra_config = extra_config.strip() or None
    p.note = note.strip() or None
    p.updated_at = datetime.utcnow()
    # model_name 变化时把新 model 同步到定价表（仅 enabled；保留管理员已设的价格，仅新增）
    if p.enabled and p.model_name:
        sync_models_to_pricing(db, [p.model_name], source=f"llm_provider:{p.name}", enabled_default=False, provider_type="llm")
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="llm_provider_update", target=p.name,
        detail=f"kind={provider_kind} base={base_url} model={model_name} prio={priority} en={p.enabled}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/llm-providers", status_code=302)


@router.post("/llm-providers/{pid}/delete")
@admin_required
def llm_providers_delete(pid: int, request: Request, db: Session = Depends(get_db)):
    p = db.query(LLMProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "not found")
    name = p.name
    db.delete(p)
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="llm_provider_delete", target=name, detail="",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/llm-providers", status_code=302)


# ---------- STT Provider ----------

@router.get("/stt-providers", response_class=HTMLResponse)
@admin_required
def stt_providers_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    providers = db.query(STTProvider).order_by(STTProvider.priority.asc(), STTProvider.id.asc()).all()
    return _render_provider_list(request, me, providers, "STT", "stt_providers")


@router.post("/stt-providers/new")
@admin_required
def stt_providers_new(
    request: Request,
    name: str = Form(...),
    provider_kind: str = Form("aliyun_asr"),
    base_url: str = Form(""),
    api_key: str = Form(""),
    model_name: str = Form(""),
    priority: int = Form(100),
    enabled: str = Form("on"),
    extra_config: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p = STTProvider(
        name=name.strip(), provider_kind=provider_kind,
        base_url=base_url.strip() or None, api_key=api_key.strip() or None,
        model_name=model_name.strip() or None, priority=priority,
        enabled=(enabled == "on"),
        extra_config=extra_config.strip() or None, note=note.strip() or None,
    )
    db.add(p)
    db.flush()
    # 新增 provider 后自动把它的 model_name 同步到 STT 定价（仅 enabled）
    if p.enabled and p.model_name:
        sync_models_to_pricing(db, [p.model_name], source=f"stt_provider:{p.name}", enabled_default=False, provider_type="stt")
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="stt_provider_add", target=name,
        detail=f"kind={provider_kind} model={model_name}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/stt-providers", status_code=302)


@router.post("/stt-providers/{pid}")
@admin_required
def stt_providers_update(
    pid: int, request: Request,
    name: str = Form(...),
    provider_kind: str = Form("aliyun_asr"),
    base_url: str = Form(""),
    api_key: str = Form(""),
    model_name: str = Form(""),
    priority: int = Form(100),
    enabled: str = Form("off"),
    extra_config: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p = db.query(STTProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "not found")
    p.name = name.strip()
    p.provider_kind = provider_kind
    p.base_url = base_url.strip() or None
    p.api_key = api_key.strip() or None
    p.model_name = model_name.strip() or None
    p.priority = priority
    p.enabled = (enabled == "on")
    p.extra_config = extra_config.strip() or None
    p.note = note.strip() or None
    p.updated_at = datetime.utcnow()
    # model_name 变化时把新 model 同步到 STT 定价
    if p.enabled and p.model_name:
        sync_models_to_pricing(db, [p.model_name], source=f"stt_provider:{p.name}", enabled_default=False, provider_type="stt")
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="stt_provider_update", target=p.name,
        detail=f"kind={provider_kind} en={p.enabled}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/stt-providers", status_code=302)


@router.post("/stt-providers/{pid}/delete")
@admin_required
def stt_providers_delete(pid: int, request: Request, db: Session = Depends(get_db)):
    p = db.query(STTProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "not found")
    name = p.name
    db.delete(p)
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="stt_provider_delete", target=name, detail="",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/stt-providers", status_code=302)


# ---------- TTS Provider ----------

@router.get("/tts-providers", response_class=HTMLResponse)
@admin_required
def tts_providers_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    providers = db.query(TTSProvider).order_by(TTSProvider.priority.asc(), TTSProvider.id.asc()).all()
    return _render_provider_list(request, me, providers, "TTS", "tts_providers")


@router.post("/tts-providers/new")
@admin_required
def tts_providers_new(
    request: Request,
    name: str = Form(...),
    provider_kind: str = Form("edge_tts"),
    base_url: str = Form(""),
    api_key: str = Form(""),
    model_name: str = Form(""),
    priority: int = Form(100),
    enabled: str = Form("on"),
    extra_config: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p = TTSProvider(
        name=name.strip(), provider_kind=provider_kind,
        base_url=base_url.strip() or None, api_key=api_key.strip() or None,
        model_name=model_name.strip() or None, priority=priority,
        enabled=(enabled == "on"),
        extra_config=extra_config.strip() or None, note=note.strip() or None,
    )
    db.add(p)
    db.flush()
    # 新增 provider 后自动把它的 model_name 同步到 TTS 定价（仅 enabled）
    if p.enabled and p.model_name:
        sync_models_to_pricing(db, [p.model_name], source=f"tts_provider:{p.name}", enabled_default=False, provider_type="tts")
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="tts_provider_add", target=name,
        detail=f"kind={provider_kind} voice={model_name}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/tts-providers", status_code=302)


@router.post("/tts-providers/{pid}")
@admin_required
def tts_providers_update(
    pid: int, request: Request,
    name: str = Form(...),
    provider_kind: str = Form("edge_tts"),
    base_url: str = Form(""),
    api_key: str = Form(""),
    model_name: str = Form(""),
    priority: int = Form(100),
    enabled: str = Form("off"),
    extra_config: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p = db.query(TTSProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "not found")
    p.name = name.strip()
    p.provider_kind = provider_kind
    p.base_url = base_url.strip() or None
    p.api_key = api_key.strip() or None
    p.model_name = model_name.strip() or None
    p.priority = priority
    p.enabled = (enabled == "on")
    p.extra_config = extra_config.strip() or None
    p.note = note.strip() or None
    p.updated_at = datetime.utcnow()
    # model_name 变化时把新 model 同步到 TTS 定价
    if p.enabled and p.model_name:
        sync_models_to_pricing(db, [p.model_name], source=f"tts_provider:{p.name}", enabled_default=False, provider_type="tts")
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="tts_provider_update", target=p.name,
        detail=f"kind={provider_kind} en={p.enabled}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/tts-providers", status_code=302)


@router.post("/tts-providers/{pid}/delete")
@admin_required
def tts_providers_delete(pid: int, request: Request, db: Session = Depends(get_db)):
    p = db.query(TTSProvider).filter_by(id=pid).first()
    if not p:
        raise HTTPException(404, "not found")
    name = p.name
    db.delete(p)
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="tts_provider_delete", target=name, detail="",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/tts-providers", status_code=302)


# ---------- TTS 音色（2026-08-29 简化：选模型 → 拉角色 → 点角色预览试听） ----------

# 常用 TTS 模型预设（选模型后展示对应角色列表，点击可预览）
TTS_MODEL_PRESETS = {
    "FunAudioLLM/CosyVoice2-0.5B": {
        "label": "CosyVoice2（SiliconFlow）",
        "voices": {
            "anna": "安娜·女声·温柔",
            "bella": "贝拉·女声·热情",
            "benjamin": "本杰明·男声·沉稳",
            "charles": "查尔斯·男声·磁性",
            "claire": "克莱尔·女声·知性",
            "david": "大卫·男声·阳光",
            "diana": "戴安娜·女声·活泼",
        },
    },
    "IndexTeam/IndexTTS-2": {
        "label": "IndexTTS-2（SiliconFlow）",
        "voices": {
            "kaize": "凯泽·男声",
            "muyun": "暮云·男声",
            "shengnan": "胜男·女声",
            "qingzhi": "青芝·女声",
        },
    },
    "fishaudio/fish-speech-1.5": {
        "label": "Fish Speech（SiliconFlow）",
        "voices": {
            "fishaudio/fish-speech-1.5:alex": "Alex·男声",
            "fishaudio/fish-speech-1.5:anna": "Anna·女声",
            "fishaudio/fish-speech-1.5:bella": "Bella·女声",
            "fishaudio/fish-speech-1.5:benjamin": "Benjamin·男声",
            "fishaudio/fish-speech-1.5:charlie": "Charlie·男声",
            "fishaudio/fish-speech-1.5:claire": "Claire·女丝",
            "fishaudio/fish-speech-1.5:david": "David·男声",
            "fishaudio/fish-speech-1.5:diana": "Diana·女声",
        },
    },
}

# edge-tts 免费兜底音色（不依赖 provider 配置即可预览）
EDGE_VOICE_PRESETS = {
    "zh-CN-XiaoxiaoNeural": "晓晓·女声·温柔",
    "zh-CN-XiaoyiNeural": "晓伊·女声·活泼",
    "zh-CN-YunjianNeural": "云健·男声·磁性",
    "zh-CN-YunxiNeural": "云希·男声·阳光",
    "zh-CN-YunxiaNeural": "云夏·男声·少年",
    "zh-CN-liaoning-XiaobeiNeural": "晓北·女声·东北",
    "zh-TW-HsiaoChenNeural": "晓臻·女声·台湾",
    "zh-HK-HiuMaanNeural": "曉曼·女声·香港",
}


@router.get("/tts-voices", response_class=HTMLResponse)
@admin_required
def tts_voices_page(request: Request, model: str = "", db: Session = Depends(get_db)):
    """TTS 音色管理（简化版）：选模型 → 列出角色 → 点击预览试听/设为默认
    2026-08-30：按音色所在 provider 分免费/收费两组（edge=免费，豆包=收费）。
    """
    me = current_admin(request)
    provider = db.query(TTSProvider).filter(TTSProvider.enabled == True) \
        .order_by(TTSProvider.priority.asc(), TTSProvider.id.asc()).first()
    current_model = model or (provider.model_name if provider else "")
    # 该模型的角色
    preset = TTS_MODEL_PRESETS.get(current_model)
    # 按 base_url 是否 siliconflow 自动匹配一次
    if preset is None and provider and "siliconflow" in (provider.base_url or "").lower():
        for k, v in TTS_MODEL_PRESETS.items():
            if current_model.startswith(k) or k in (current_model or ""):
                preset = v
                break
    # 当前设备音色占用情况
    devices_using = {}
    for d in db.query(Device).filter(Device.tts_voice.isnot(None)).all():
        devices_using.setdefault(d.tts_voice, []).append(d.id)
    current_voice = (provider.extra_config and __import__("json").loads(provider.extra_config).get("voice")) if provider and provider.extra_config else None
    try:
        import json as _json
        current_voice = (_json.loads(provider.extra_config).get("voice") if provider and provider.extra_config else None)
    except Exception:
        current_voice = None
    # 2026-08-30：音色按 免费/收费 两组都展示，方便管理员预览/切换
    # - 当前 provider 是 doubao 时：收费=豆包音色，免费=edge 音色（兜底）
    # - 当前 provider 是 edge 时：免费=edge 音色（不展示收费区，因为豆包未启用）
    # - 其他 provider：不展示这两类，保留旧 SiliconFlow 行为
    from app.services.tts_voices import (
        get_voice_catalog, voice_tier, PROVIDER_LABELS,
    )
    cur_kind = getattr(provider, "provider_kind", "") or ""
    # 2026-09-23：通用化 —— 收费区=当前 provider 自己的音色目录（豆包/千问/...），
    # 免费区=edge 兜底音色；不再硬编码 doubao_tts，接新 provider 无需改这里。
    paid_voices: list = get_voice_catalog(cur_kind) if cur_kind and cur_kind != "edge_tts" else []
    free_voices: list = get_voice_catalog("edge_tts")
    cur_kind_label = PROVIDER_LABELS.get(cur_kind) or (provider.name if provider else "")
    return request.app.state.templates.TemplateResponse(
        request, "admin/tts_voices.html",
        {"request": request, "me": me,
         "models": TTS_MODEL_PRESETS, "edge_voices": EDGE_VOICE_PRESETS,
         "paid_voices": paid_voices,
         "free_voices": free_voices,
         "cur_kind": cur_kind,
         "cur_kind_label": cur_kind_label,
         "provider": provider, "current_model": current_model,
         "current_preset": preset, "current_voice": current_voice,
         "devices_using": devices_using},
    )


@router.get("/tts-preview")
@admin_required
async def tts_preview(request: Request, voice: str = "", model: str = "",
                      db: Session = Depends(get_db)):
    """点击角色试听：合成一句话返回 audio/mpeg（走当前 TTS provider，不落库）

    ⚠️ 必须做目录白名单校验：非法/跨 provider 音色直送上游会 HTTP 400，
    而 synthesize_text 内部会静默降级到 edge —— 管理员会听到「别人的声音」却
    以为是自己选的。这里直接 400 拒绝，与客户侧 role_preview 口径一致。
    """
    from fastapi.responses import Response
    from app.services.tts import synthesize_text, pick_tts_provider

    voice = (voice or "").strip()
    if not voice:
        return Response(status_code=400)

    # 当前启用的 provider（决定合法音色目录）
    prov = pick_tts_provider(db)
    kind = (getattr(prov, "provider_kind", None) or "edge_tts") if prov else "edge_tts"

    # edge 免费音色：名字带 Neural（edge 命名规范）
    is_edge_name = voice.endswith("Neural")
    # 校验统一走 tts_voices.validate_voice（2026-09-23 收口，避免多处漂移）
    from app.services.tts_voices import validate_voice
    if not validate_voice(kind, voice):
        return Response(status_code=400)

    text = "你好，我是直播间 AI 卖货助手，这是我的声音，欢迎选购。"
    if is_edge_name:
        audio, fmt = await synthesize_text(text, db=None, voice=voice)
    else:
        v = voice if ":" in voice else (f"{model}:{voice}" if model else voice)
        audio, fmt = await synthesize_text(text, db=db, voice=v)
    if not audio:
        return Response(status_code=502)
    return Response(content=audio, media_type="audio/mpeg")


@router.post("/tts-default-voice")
@admin_required
def tts_default_voice(request: Request,
                      voice: str = Form(...),
                      db: Session = Depends(get_db)):
    """把所选角色设为 provider 默认音色（写 provider.extra_config.voice）"""
    me = current_admin(request)
    provider = db.query(TTSProvider).filter(TTSProvider.enabled == True) \
        .order_by(TTSProvider.priority.asc(), TTSProvider.id.asc()).first()
    if not provider:
        raise HTTPException(404, "no enabled tts provider")
    # 白名单校验（2026-09-23）：脏音色写进 provider 默认，会让所有未自选音色的
    # 设备在合成时被上游 400 → 静默降级 edge，听起来「音色不对」却无任何告警。
    from app.services.tts_voices import validate_voice
    _kind = (getattr(provider, "provider_kind", None) or "edge_tts")
    if not validate_voice(_kind, voice):
        raise HTTPException(400, "invalid voice for provider %s: %s" % (_kind, voice.strip()))
    try:
        extra = json.loads(provider.extra_config) if provider.extra_config else {}
    except Exception:
        extra = {}
    extra["voice"] = voice.strip()
    provider.extra_config = json.dumps(extra, ensure_ascii=False)
    provider.updated_at = datetime.utcnow()
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="tts_default_voice",
                    target=provider.name, detail=f"voice={voice.strip()}",
                    ip=request.client.host if request.client else None))
    db.commit()
    return RedirectResponse("/cyw800/tts-voices", status_code=302)


# ============================================================
# 健康监控 + 用量统计
# ============================================================

@router.get("/health", response_class=HTMLResponse)
def health_check_page(request: Request, db: Session = Depends(get_db)):
    """健康检查：同一 URL 两种调用方，靠 Accept 分流（av110）。

    为什么在**同一条路由内部**分流，而不是新加一条同名路由：
    Starlette 按注册顺序取首个匹配，同名路径加第二条永远轮不到
    （真实 HTTP 触达不到，表面修好、实际白加代码）。
    两条同名路由也无法做到「一条给浏览器、一条给脚本」——
    因为脚本请求也会先撞上浏览器那条。
    所以只有一个办法：一条路由，函数内部按调用方分流。

    分流依据 `Accept` 头（浏览器必带 text/html；curl 默认 */*、urllib 默认缺失）：
      · 浏览器 → 正常渲染「服务健康」页面（原行为，@admin_required 仍在）
      · 探活脚本 → 200 JSON（不查库、不鉴权，与裸 /health 等价，不新增暴露面）

    修的是历史老坑：此前探活脚本打这个 URL 会吃到 @admin_required 抛出的
    302 → /cyw800/login，而脚本若跟随重定向，就会把登录页的 200 当成健康 200
    （历史多次「假通过」的根源）。现在脚本拿到的是真实 200 JSON。
    """
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" not in accept:
        # 探活口径：不查库、不鉴权，只回存活事实
        return JSONResponse({"ok": True, "ts": datetime.utcnow().isoformat() + "Z"})

    # 浏览器口径：沿用登录墙 + provider 全检页面
    if current_admin(request) is None:
        return RedirectResponse("/cyw800/login", status_code=302)
    results = health_svc.run_all_checks(db)
    return request.app.state.templates.TemplateResponse(
        request, "admin/health.html",
        {"request": request, "results": results, "me": current_admin(request)},
    )


# ============================================================
# 固件烧录（2026-09-07，需求24）
# 与客户中心 /client/firmware 同一套服务，区别：
#   admin 可查任意 MAC 溯源归属客户；客户只能烧自己账号下的设备。
# 架构：云端无 USB 口 → 生成烧录包（固件 + 一键 bat）供本地双击执行。
# ============================================================

@router.get("/firmware", response_class=HTMLResponse)
@admin_required
def firmware_page(request: Request, mac: str = "", db: Session = Depends(get_db)):
    """烧录固件页：选择板型+屏幕生成烧录包；可按 MAC 溯源设备"""
    from app.services import firmware_catalog as fwcat
    from app.services import flash_package as fwpkg

    payload = fwcat.page_payload()

    # 「本机信息」取最近上报过的设备
    latest = db.query(Device).filter(Device.hardware_model.isnot(None)) \
        .order_by(desc(Device.last_seen_at)).first()
    if not latest:
        latest = db.query(Device).order_by(desc(Device.id)).first()

    machine = fwcat.describe_machine(
        _chip_guess(latest.hardware_model if latest else ""),
        latest.hardware_model if latest else "",
        latest.firmware_version if latest else "",
    )
    if latest:
        machine["device_name"] = _device_label(latest)
        machine["mac"] = latest.mac
        cust = db.query(Customer).filter(Customer.id == latest.customer_id).first()
        machine["customer_name"] = _customer_label(cust)

    # 按 MAC 溯源（可选）
    if mac.strip():
        target = fwcat.find_by_mac(db, mac)
        if target:
            cust = db.query(Customer).filter(Customer.id == target.customer_id).first()
            machine = fwcat.describe_machine(
                _chip_guess(target.hardware_model or ""),
                target.hardware_model or "",
                target.firmware_version or "",
            )
            machine["device_name"] = _device_label(target)
            machine["mac"] = target.mac
            machine["customer_name"] = _customer_label(cust)
        else:
            machine = {"recognized": False}

    fw_items = []
    for it in fwpkg.verify_all():
        meta = fwcat.FIRMWARE_FILES.get(it.get("key") or "", {}) or {}
        fw_items.append({
            "ok": bool(it.get("ok")),
            "key": it.get("key"),
            "display_name": meta.get("display_name", it.get("key")),
            "version": meta.get("version", ""),
            "size_text": fwpkg.human_size(it.get("size") or 0),
            "error": it.get("error", ""),
        })

    return request.app.state.templates.TemplateResponse(
        request, "admin/firmware.html",
        {
            "request": request, "me": current_admin(request),
            "boards": payload["boards"],
            "screens": payload["screens"],
            "boards_json": json.dumps(payload["boards"], ensure_ascii=False),
            "screens_json": json.dumps(payload["screens"], ensure_ascii=False),
            "machine": machine,
            "firmware_files": fw_items,
            "catalog_stats": payload["stats"],
            "mac_query": mac.strip(),
            # av100：在线烧录总开关（Web Serial + esptool-js）
            "online_flash_enabled": bool(getattr(fwcat, "ONLINE_FLASH_ENABLED", False)),
            # av101：在线烧录可调参数 —— 波特率档位 / 握手看门狗 / 自动重试次数
            "bauds": payload.get("bauds") or [],
            "bauds_json": json.dumps(payload.get("bauds") or [], ensure_ascii=False),
            "default_baud": payload.get("default_baud", 460800),
            "handshake_timeout_ms": payload.get("handshake_timeout_ms", 20000),
            "handshake_retry": payload.get("handshake_retry", 2),
        },
    )


def _device_label(dev) -> str:
    """设备的展示名。Device 表没有 name 字段，用备注/设备号兜底。"""
    if dev is None:
        return ""
    return (getattr(dev, "remark", "") or "").strip() \
        or dev.device_id or dev.mac or f"设备 {dev.id}"


def _customer_label(cust) -> str:
    """客户的展示名。Customer 表没有 username 字段，用昵称/手机号兜底。"""
    if cust is None:
        return ""
    return (getattr(cust, "nickname", "") or "").strip() or cust.phone or ""


def _chip_guess(hardware_model: str) -> str:
    """设备上报的板型串不一定带芯片，按关键字兜底推断。"""
    hm = (hardware_model or "").lower()
    if "c3" in hm:
        return "esp32c3"
    if "s3" in hm or "bread-compact" in hm or "lcd" in hm:
        return "esp32s3"
    return ""


@router.post("/firmware/package")
@admin_required
async def firmware_build_package(request: Request, db: Session = Depends(get_db)):
    """生成并返回烧录包（zip 流），供管理员/产线下载使用"""
    from app.services import firmware_catalog as fwcat
    from app.services import flash_package as fwpkg

    form = await request.form()
    board_key = (form.get("board_key") or "").strip()
    screen_key = (form.get("screen_key") or "").strip()
    mac = (form.get("mac") or "").strip()

    plan = fwcat.resolve(board_key, screen_key)
    if not plan.get("ok"):
        return JSONResponse({"ok": False, "error": plan.get("error")}, status_code=400)

    pkg = fwpkg.build_package(board_key, screen_key)
    if not pkg.get("ok"):
        return JSONResponse({"ok": False, "error": pkg.get("error")}, status_code=400)

    me = current_admin(request)
    db.add(AuditLog(
        actor_type="admin", actor_id=me["id"], action="firmware_download",
        target=mac or "-",
        detail=f"board={board_key} screen={screen_key} size={pkg['size']}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()

    return StreamingResponse(
        io.BytesIO(pkg["data"]),
        media_type="application/zip",
        headers={
            # 中文名必须走 RFC 5987 编码，否则 Starlette 写 latin-1 头会 500
            "Content-Disposition": fwpkg.content_disposition(pkg["filename"]),
            "X-Package-Size": str(pkg["size"]),
        },
    )


@router.get("/firmware/check")
@admin_required
def firmware_check(request: Request):
    """固件体检：核对 app/firmware 下固件是否存在、大小与 md5 是否匹配"""
    from app.services import firmware_catalog as fwcat
    from app.services import flash_package as fwpkg

    items = []
    for it in fwpkg.verify_all():
        meta = fwcat.FIRMWARE_FILES.get(it.get("key") or "", {}) or {}
        items.append({
            "key": it.get("key"),
            "ok": bool(it.get("ok")),
            "display_name": meta.get("display_name", it.get("key")),
            "version": meta.get("version", ""),
            "size_text": fwpkg.human_size(it.get("size") or 0),
            "md5": it.get("md5", ""),
            "error": it.get("error", ""),
        })
    return JSONResponse({"ok": True, "items": items})


@router.get("/firmware/online-plan")
@admin_required
def firmware_online_plan(request: Request, board: str = "", screen: str = "", db: Session = Depends(get_db)):
    """在线烧录参数（av100，管理后台）：给浏览器 esptool-js 用的板型/屏幕/芯片/固件指纹。

    产线为新设备预烧时走这条；浏览器拿到后自己向 ``/cyw800/firmware/raw`` 拉固件字节流，
    在本地写串口，服务端全程不接触串口。
    """
    from app.services import flash_package as fwpkg

    plan = fwpkg.online_plan(board, screen, raw_base="/cyw800")
    if not plan.get("ok"):
        return JSONResponse({"ok": False, "error": plan.get("error") or "参数无效"}, status_code=400)
    return JSONResponse({"ok": True, "plan": plan})


@router.get("/firmware/raw")
@admin_required
def firmware_raw(request: Request, board: str = "", screen: str = "", db: Session = Depends(get_db)):
    """下载固件 bin 字节流（av100，管理后台），供浏览器在线烧录。

    与 ``/cyw800/firmware/package``（zip 烧录包）的区别：这里只给**一份 bin**，
    浏览器读成 ArrayBuffer 后直接写芯片，不落地成文件。
    """
    from app.services import flash_package as fwpkg

    plan = fwpkg.online_plan(board, screen, raw_base="/cyw800")
    if not plan.get("ok"):
        return JSONResponse({"ok": False, "error": plan.get("error") or "参数无效"}, status_code=400)

    fw = plan["firmware"]
    try:
        data = fwpkg.read_firmware_bytes(fw["key"])
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": f"固件文件缺失：{exc}"}, status_code=404)

    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/octet-stream",
        headers={
            # 下发的是裸固件，ASCII 降级名要 .bin，不能变成 xxx.bin.zip
            "Content-Disposition": fwpkg.content_disposition(fw["filename"], fallback_ext=".bin"),
            "Content-Length": str(len(data)),
            "X-Firmware-Md5": fw["md5"],
            "X-Firmware-Size": str(len(data)),
            "Cache-Control": "no-store",
            "Access-Control-Expose-Headers": "X-Firmware-Md5, X-Firmware-Size, Content-Length",
        },
    )


# ============================================================
# 设备管理：批量改 voice
# ============================================================

@router.post("/devices/{did}/voice")
@admin_required
def device_update_voice(did: int, request: Request,
                        tts_voice: str = Form(""),
                        db: Session = Depends(get_db)):
    dev = db.query(Device).filter(Device.id == did).first()
    if not dev:
        raise HTTPException(404, "device not found")
    # 白名单校验（2026-09-23）：device.tts_voice 是覆盖型字段，优先级高于角色映射，
    # 脏值会直接污染该设备语音链路 → 上游 400 → 静默降级 edge。
    # 空值 = 清空为「跟随角色」，是合法操作，不拦。
    _v = (tts_voice or "").strip()
    if _v:
        from app.services.tts_voices import validate_voice, current_provider_kind
        _kind = current_provider_kind(db)
        if not validate_voice(_kind, _v):
            raise HTTPException(400, "invalid voice for provider %s: %s" % (_kind, _v))
    dev.tts_voice = (tts_voice or "").strip() or None
    db.add(AuditLog(
        actor_type="admin", actor_id=current_admin(request)["id"],
        action="device_set_voice", target=dev.mac,
        detail=f"voice={dev.tts_voice or ''}",
        ip=request.client.host if request.client else None,
    ))
    db.commit()
    return RedirectResponse("/cyw800/devices", status_code=302)


# ============================================================
# 对话历史（每设备多轮记录，pipeline 实时持久化）
# ============================================================
# 话术库已迁移到客户中心 /client/scripts（2026-08-29），admin 不再维护。


@router.get("/dialogs", response_class=HTMLResponse)
@admin_required
def dialogs_list(request: Request, db: Session = Depends(get_db), limit: int = 50):
    sessions = db.query(DialogSession).order_by(
        DialogSession.last_active_at.desc()
    ).limit(limit).all()
    # 关联设备 + 客户名（避免 N+1 一次取齐）
    device_ids = {s.device_id for s in sessions}
    customer_ids = {s.customer_id for s in sessions}
    devices = {d.id: d for d in db.query(Device).filter(Device.id.in_(device_ids)).all()} if device_ids else {}
    customers = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(customer_ids)).all()} if customer_ids else {}
    return request.app.state.templates.TemplateResponse(
        request, "admin/dialogs.html",
        {
            "request": request, "sessions": sessions,
            "devices": devices, "customers": customers,
            "me": current_admin(request), "limit": limit,
        },
    )


@router.get("/dialogs/{sid}", response_class=HTMLResponse)
@admin_required
def dialogs_detail(sid: int, request: Request, db: Session = Depends(get_db)):
    sess = db.query(DialogSession).filter(DialogSession.id == sid).first()
    if not sess:
        raise HTTPException(404, "session not found")
    msgs = db.query(DialogMessage).filter(
        DialogMessage.session_id == sid
    ).order_by(DialogMessage.id.asc()).all()
    dev = db.query(Device).filter(Device.id == sess.device_id).first()
    cust = db.query(Customer).filter(Customer.id == sess.customer_id).first()
    return request.app.state.templates.TemplateResponse(
        request, "admin/dialog_detail.html",
        {
            "request": request, "sess": sess, "msgs": msgs,
            "dev": dev, "cust": cust, "me": current_admin(request),
        },
    )


# ============================================================
# 直播会话排查（2026-08-29：直播助手页面已迁移到客户中心 /client/live，
# 这里仅保留只读的会话详情，供管理员排查历史直播问题）
# ============================================================

@router.get("/live/sessions/{sid}", response_class=HTMLResponse)
@admin_required
def live_session_detail(sid: int, request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    sess: LiveDialogSession | None = db.query(LiveDialogSession).filter_by(id=sid).first()
    if not sess:
        raise HTTPException(404, "live session not found")
    msgs = db.query(LiveDialogMessage).filter_by(session_id=sid) \
        .order_by(LiveDialogMessage.id.asc()).all()
    cust = db.query(Customer).filter(Customer.id == sess.customer_id).first()
    # 模板用 dict 字段，绕开 SQLAlchemy __getattr__ 拦截
    sess_view = {
        "id": sess.id,
        "customer_phone": cust.phone if cust else "?",
        "live_url": sess.live_url,
        "started_at": sess.started_at,
        "last_active_at": sess.last_active_at,
        "closed_at": sess.closed_at,
        "barrage_count": sess.barrage_count,
        "reply_count": sess.reply_count,
        "total_prompt_tokens": sess.total_prompt_tokens,
        "total_completion_tokens": sess.total_completion_tokens,
        "total_amount_cents": sess.total_amount_cents,
    }
    return request.app.state.templates.TemplateResponse(
        request, "admin/live_session_detail.html",
        {"request": request, "me": me, "sess": sess_view, "msgs": msgs},
    )


# ============================================================
# 算力码管理（需求22，2026-09-04 订阅天数卡）
# ============================================================

@router.get("/compute-codes", response_class=HTMLResponse)
@admin_required
def compute_codes_list(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    ok_msg = request.query_params.get("ok", "")
    # 汇总统计
    total = db.query(func.count(ComputeCode.id)).scalar() or 0
    unused = db.query(func.count(ComputeCode.id)).filter(ComputeCode.status == "unused").scalar() or 0
    activated = db.query(func.count(ComputeCode.id)).filter(ComputeCode.status == "activated").scalar() or 0
    total_days = db.query(func.sum(ComputeCode.days)).filter(ComputeCode.status == "activated").scalar() or 0
    # 利润统计（2026-09-19）：已激活码确认收入 + 未定价提醒
    revenue_cents = (db.query(func.coalesce(func.sum(ComputeCode.price_cents), 0))
                     .filter(ComputeCode.status == "activated").scalar() or 0)
    unpriced = (db.query(func.count(ComputeCode.id))
                .filter(ComputeCode.status == "activated",
                        or_(ComputeCode.price_cents.is_(None), ComputeCode.price_cents == 0))
                .scalar() or 0)

    rows = db.query(ComputeCode).order_by(desc(ComputeCode.id)).limit(500).all()
    # 客户手机号映射
    cust_ids = {r.activated_customer_id for r in rows if r.activated_customer_id}
    cust_map = {}
    if cust_ids:
        for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all():
            cust_map[c.id] = c.phone

    view_rows = []
    for r in rows:
        view_rows.append({
            "id": r.id,
            "code": r.code,
            "days": r.days,
            # 需求29：每日限时（0=不改变账号设置）。getattr 兜老库尚未 ALTER 的瞬间
            "daily_hours": int(getattr(r, "daily_hours", 0) or 0),
            # 利润统计：售价（分）。getattr 兜迁移未跑完的瞬间
            "price_cents": int(getattr(r, "price_cents", 0) or 0),
            "status": r.status,
            "customer_phone": cust_map.get(r.activated_customer_id) or "",
            "activated_at": r.activated_at,
            "expires_at": r.expires_at,
            "remark": r.remark or "",
            "created_at": r.created_at,
        })
    return request.app.state.templates.TemplateResponse(
        request, "admin/compute_codes.html",
        {
            "request": request, "me": me,
            "stats": {"total": total, "unused": unused, "activated": activated,
                      "total_days": total_days, "revenue_cents": int(revenue_cents),
                      "unpriced": int(unpriced)},
            "rows": view_rows, "ok_msg": ok_msg,
            "now": datetime.utcnow(),
        },
    )


@router.post("/compute-codes/generate")
@admin_required
def compute_codes_generate_form(
    request: Request,
    days: int = Form(...),
    count: int = Form(1),
    remark: str = Form(""),
    daily_hours: int = Form(0),
    price_yuan: str = Form(""),
    db: Session = Depends(get_db),
):
    me = current_admin(request)
    # 售价（元，可选）→ 分。空串/0 = 暂不定价
    raw_price = str(price_yuan or "").strip()
    price_cents = 0
    if raw_price:
        try:
            price_cents = int(round(float(raw_price) * 100))
        except ValueError:
            raise HTTPException(400, "售价格式不正确（示例：299 或 299.50）")
        if price_cents < 0 or price_cents > 100_000_000:
            raise HTTPException(400, "售价超出合理范围")
    try:
        rows = cp.generate_codes(db, days, count, admin_id=me["id"], remark=remark.strip(),
                                 daily_hours=daily_hours, price_cents=price_cents)
        n = len(rows)
    except Exception as e:
        raise HTTPException(400, f"生成失败：{e}")
    suffix = f"，每日限 {daily_hours} 小时" if daily_hours else ""
    if price_cents:
        suffix += f"，售价 {price_cents / 100:g} 元"
    url = f"/cyw800/compute-codes?ok={urllib.parse.quote(f'已生成 {n} 个 {days} 天算力码{suffix}')}"
    return RedirectResponse(url, status_code=303)


@router.post("/compute-codes/{cid}/price")
@admin_required
def compute_code_set_price(
    cid: int,
    request: Request,
    price_yuan: str = Form(...),
    db: Session = Depends(get_db),
):
    """补填/修改单个算力码售价（利润统计用，2026-09-19）。填 0 = 取消定价。"""
    raw = str(price_yuan or "").strip()
    try:
        cents = int(round(float(raw) * 100)) if raw else 0
    except ValueError:
        raise HTTPException(400, "售价格式不正确")
    if cents < 0 or cents > 100_000_000:
        raise HTTPException(400, "售价超出合理范围")
    row = db.query(ComputeCode).filter(ComputeCode.id == cid).first()
    if not row:
        raise HTTPException(404, "算力码不存在")
    row.price_cents = cents
    db.commit()
    _log.info("[profit] code %s price -> %d cents (by admin %s)", row.code, cents,
              current_admin(request).get("id"))
    msg = f"算力码 {row.code} 售价已设为 {cents / 100:g} 元" if cents else f"算力码 {row.code} 已取消定价"
    url = f"/cyw800/compute-codes?ok={urllib.parse.quote(msg)}"
    return RedirectResponse(url, status_code=303)


@router.post("/compute-codes/delete")
@admin_required
def compute_codes_delete_form(
    request: Request,
    code_ids: list[int] = Form(...),
    db: Session = Depends(get_db),
):
    me = current_admin(request)
    if not code_ids:
        raise HTTPException(400, "未选择要删除的算力码")
    try:
        n = cp.delete_unused_codes(db, code_ids, admin_id=me["id"])
    except Exception as e:
        raise HTTPException(400, f"删除失败：{e}")
    url = f"/cyw800/compute-codes?ok={urllib.parse.quote(f'已删除 {n} 个未激活算力码（已激活码不删除）')}"
    return RedirectResponse(url, status_code=303)


# ============================================================
# 利润统计（2026-09-19）：收入 − 成本 = 毛利
# ------------------------------------------------------------
# 口径（与 docs/成本核算_2026-09-16.md / 记忆档案绑定）：
# - 收入按「北京时间自然日」归集：算力码按激活日（price_cents）、充值按 paid_at
# - 成本 = 当日直播时长 × 1.69 元/小时（TTS 91.6% + LLM 8.4%，重算用 tools/_run_cost_probe.py）
# - 直播时长由 live_dialog_session 现算（同每日限时口径），进行中场次算到当下，跨天场次按天分摊
# - 未定价（price_cents=0）的已激活码不计收入，算力码管理页可随时补填
# ============================================================

# ⚠️ 改成本单价必须先重算成本探针，别拍脑袋
COST_PER_HOUR_CENTS = 169  # 1.69 元/直播小时


@router.get("/profit", response_class=HTMLResponse)
@admin_required
def profit_page(request: Request, days: int = 30, db: Session = Depends(get_db)):
    me = current_admin(request)
    if days not in (1, 7, 30, 90):
        days = 30
    now = datetime.utcnow()

    # 最近 N 个北京时间自然日（含今天），升序
    bj_today = (now + timedelta(hours=8)).replace(hour=0, minute=0, second=0, microsecond=0)
    ranges = []
    for i in range(days - 1, -1, -1):
        bj_start = bj_today - timedelta(days=i)
        utc_start = bj_start - timedelta(hours=8)
        ranges.append((bj_start.strftime("%Y-%m-%d"), utc_start, utc_start + timedelta(days=1)))
    win_start, win_end = ranges[0][1], ranges[-1][2]

    # ---- 收入1：算力码激活（按激活日归集）----
    code_income: dict[str, int] = {}
    code_rows = (db.query(ComputeCode)
                 .filter(ComputeCode.status == "activated",
                         ComputeCode.activated_at >= win_start,
                         ComputeCode.activated_at < win_end).all())
    for r in code_rows:
        if not r.activated_at:
            continue
        d = (r.activated_at + timedelta(hours=8)).strftime("%Y-%m-%d")
        code_income[d] = code_income.get(d, 0) + int(getattr(r, "price_cents", 0) or 0)

    # ---- 收入2：充值成功订单 ----
    rech_income: dict[str, int] = {}
    rech_rows = (db.query(RechargeOrder)
                 .filter(RechargeOrder.pay_status == "paid",
                         RechargeOrder.paid_at >= win_start,
                         RechargeOrder.paid_at < win_end).all())
    for r in rech_rows:
        if not r.paid_at:
            continue
        d = (r.paid_at + timedelta(hours=8)).strftime("%Y-%m-%d")
        rech_income[d] = rech_income.get(d, 0) + int(r.amount_cents or 0)

    # ---- 成本：直播时长现算（口径同每日限时 get_daily_used_seconds，跨天分摊）----
    day_seconds = {d: 0.0 for d, _, _ in ranges}
    sess_rows = (db.query(LiveDialogSession.started_at, LiveDialogSession.closed_at)
                 .filter(LiveDialogSession.started_at < win_end,
                         or_(LiveDialogSession.closed_at.is_(None),
                             LiveDialogSession.closed_at >= win_start)).all())
    for st, en in sess_rows:
        if not st:
            continue
        for d, s0, e0 in ranges:
            lo = max(st, s0)
            hi = min(en or now, e0, now)
            if hi > lo:
                day_seconds[d] += (hi - lo).total_seconds()

    daily = []
    for d, _, _ in ranges:
        seconds = day_seconds[d]
        cost = int(round(seconds / 3600.0 * COST_PER_HOUR_CENTS))
        income = code_income.get(d, 0) + rech_income.get(d, 0)
        daily.append({
            "day": d,
            "code_income_cents": code_income.get(d, 0),
            "rech_income_cents": rech_income.get(d, 0),
            "income_cents": income,
            "live_hours": seconds / 3600.0,
            "cost_cents": cost,
            "profit_cents": income - cost,
        })

    # ---- 卡型汇总（全部已激活码，不限窗口）----
    card_rows = (db.query(ComputeCode.days,
                          func.count(ComputeCode.id),
                          func.coalesce(func.sum(ComputeCode.price_cents), 0))
                 .filter(ComputeCode.status == "activated")
                 .group_by(ComputeCode.days).order_by(ComputeCode.days).all())
    card_summary = [{"days": int(d), "cnt": int(c), "revenue_cents": int(p or 0)}
                    for d, c, p in card_rows]

    # ---- 未定价提醒 ----
    unpriced = (db.query(func.count(ComputeCode.id))
                .filter(ComputeCode.status == "activated",
                        or_(ComputeCode.price_cents.is_(None), ComputeCode.price_cents == 0))
                .scalar() or 0)

    totals = {
        "income_cents": sum(r["income_cents"] for r in daily),
        "code_income_cents": sum(r["code_income_cents"] for r in daily),
        "rech_income_cents": sum(r["rech_income_cents"] for r in daily),
        "cost_cents": sum(r["cost_cents"] for r in daily),
        "profit_cents": sum(r["profit_cents"] for r in daily),
        "live_hours": sum(r["live_hours"] for r in daily),
    }
    return request.app.state.templates.TemplateResponse(
        request, "admin/profit.html",
        {"request": request, "me": me, "daily": daily, "days": days,
         "totals": totals, "cards": card_summary, "unpriced": int(unpriced),
         "cost_per_hour_cents": COST_PER_HOUR_CENTS},
    )


# ============================================================
# av102 代理管理（仅超级管理员可见/可操作）
# ------------------------------------------------------------
# 总后台在这里新增代理：填手机号 + 密码 → 选套餐模板 → 微调权限勾选。
# 保存后自动生成 agent_code（客户登录地址前缀），页面提供一键复制链接。
# ============================================================

def _gen_agent_code(db: Session, seed: str = "", exclude_id: int | None = None) -> str:
    """生成 admin.agent_code 唯一 slug（4-32 位小写字母数字）"""
    import re as _re
    import secrets as _secrets
    for _ in range(30):
        base = _re.sub(r"[^a-z0-9]", "", (seed or "").lower())
        if len(base) < 8:
            base = base + _secrets.token_hex(6)
        code = base[:8]
        hit = (db.query(Admin)
               .filter(Admin.agent_code == code)
               .filter(Admin.id != (exclude_id or -1))
               .first())
        if not hit:
            return code
        seed = ""  # 撞了就纯随机重试
    return _secrets.token_hex(4)[:8]


def _norm_agent_code(raw: str) -> str:
    """规范化用户自定义前缀：只留字母数字下划线短横线，小写化"""
    import re as _re
    return _re.sub(r"[^A-Za-z0-9_-]", "", (raw or "").strip())[:32].lower()


def _check_agent_code(db: Session, code: str, exclude_id: int | None = None) -> str:
    """校验自定义前缀，返回错误文案（空串=通过）"""
    if len(code) < 4:
        return "地址前缀至少 4 位（只能用字母、数字、下划线、短横线）"
    if len(code) > 32:
        return "地址前缀最多 32 位"
    if code.isdigit() and len(code) >= 7:
        return "地址前缀不能是长串纯数字（会泄露手机号，建议掺入字母）"
    hit = (db.query(Admin)
           .filter(Admin.agent_code == code)
           .filter(Admin.id != (exclude_id or -1))
           .first())
    if hit:
        return "该地址前缀已被占用，换一个试试"
    return ""


def _agent_rows(db: Session):
    """代理列表 + 各自的客户数/设备数/已发码数"""
    agents = (db.query(Admin)
              .filter(Admin.role == "agent")
              .order_by(desc(Admin.id)).all())
    rows = []
    for a in agents:
        cust_n = db.query(func.count(Customer.id)).filter(Customer.agent_id == a.id).scalar() or 0
        dev_n = db.query(func.count(Device.id)).filter(Device.agent_id == a.id).scalar() or 0
        code_n = db.query(func.count(ComputeCode.id)).filter(ComputeCode.created_by == a.id).scalar() or 0
        rows.append({"a": a, "cust_n": cust_n, "dev_n": dev_n, "code_n": code_n,
                     "mods": agent_modules(a.permissions)})
    return rows


@router.get("/agents", response_class=HTMLResponse)
@super_required
def agents_list(request: Request, ok: str = "", err: str = "", db: Session = Depends(get_db)):
    me = current_admin(request)
    return request.app.state.templates.TemplateResponse(
        request, "admin/agents.html",
        {"request": request, "me": me, "rows": _agent_rows(db),
         "modules": AGENT_MODULES, "templates": AGENT_TEMPLATES,
         "ok": ok, "err": err,
         "public_host": request.headers.get("host", "")},
    )


@router.get("/agents/new", response_class=HTMLResponse)
@super_required
def agent_new_page(request: Request, db: Session = Depends(get_db)):
    me = current_admin(request)
    return request.app.state.templates.TemplateResponse(
        request, "admin/agent_edit.html",
        {"request": request, "me": me, "a": None,
         "modules": AGENT_MODULES, "templates": AGENT_TEMPLATES,
         "selected": [], "err": "",
         "public_host": request.headers.get("host", "")},
    )


@router.post("/agents/new")
@super_required
def agent_new_submit(
    request: Request,
    phone: str = Form(...),
    password: str = Form(...),
    name: str = Form(""),
    remark: str = Form(""),
    template: str = Form("basic"),
    agent_code: str = Form(""),
    modules: list[str] = Form([]),
    db: Session = Depends(get_db),
):
    me = current_admin(request)
    phone = phone.strip()

    def _fail(msg: str):
        return request.app.state.templates.TemplateResponse(
            request, "admin/agent_edit.html",
            {"request": request, "me": me, "a": None,
             "modules": AGENT_MODULES, "templates": AGENT_TEMPLATES,
             "selected": modules or list(AGENT_TEMPLATES.get(template, ("", []))[1]),
             "err": msg, "form": {"phone": phone, "name": name, "remark": remark,
                                  "agent_code": agent_code},
             "public_host": request.headers.get("host", "")},
            status_code=400,
        )

    if not phone.isdigit() or len(phone) != 11:
        return _fail("手机号必须是 11 位数字")
    # 与编辑路由保持一致：统一 strip 后再判长/入库，
    # 否则新建时若密码带首尾空格，登录端也 strip 就会永久登不进。
    password = password.strip()
    if len(password) < 6:
        return _fail("密码至少 6 位")
    if db.query(Admin).filter(Admin.phone == phone).first():
        return _fail("该手机号已存在（代理或管理员）")

    # 勾选为空时回落套餐模板
    chosen = modules or list(AGENT_TEMPLATES.get(template, ("", []))[1])
    # 自定义地址前缀优先；否则按手机号生成（生成器内已保证唯一）
    want_code = _norm_agent_code(agent_code)
    if want_code:
        code_msg = _check_agent_code(db, want_code)
        if code_msg:
            return _fail(code_msg)
        code = want_code
    else:
        code = _gen_agent_code(db, seed=phone)
    # username 占位：admin 表 username 唯一索引非空，代理实际用 phone 登录
    uname = f"agent_{phone}"
    while db.query(Admin).filter(Admin.username == uname).first():
        uname = f"agent_{phone}_{uuid.uuid4().hex[:4]}"

    a = Admin(
        username=uname,
        password_hash=hash_password(password),
        name=name.strip() or f"代理{phone[-4:]}",
        role="agent",
        is_active=True,
        phone=phone,
        agent_code=code,
        permissions=build_permissions(chosen),
        remark=remark.strip() or None,
    )
    db.add(a)
    db.flush()
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="create_agent",
                    target=str(a.id),
                    detail=f"phone={phone}, code={code}, modules={','.join(chosen)}",
                    ip=request.client.host if request.client else None))
    db.commit()
    url = f"/cyw800/agents?ok={urllib.parse.quote(f'代理「{a.name}」已创建，客户登录地址：/a/{code}/client/login')}"
    return RedirectResponse(url, status_code=303)


@router.get("/agents/{aid}", response_class=HTMLResponse)
@super_required
def agent_edit_page(request: Request, aid: int, db: Session = Depends(get_db)):
    me = current_admin(request)
    a = (db.query(Admin).filter(Admin.id == aid).filter(Admin.role == "agent").first())
    if not a:
        return RedirectResponse("/cyw800/agents", status_code=302)
    cust_n = db.query(func.count(Customer.id)).filter(Customer.agent_id == a.id).scalar() or 0
    dev_n = db.query(func.count(Device.id)).filter(Device.agent_id == a.id).scalar() or 0
    return request.app.state.templates.TemplateResponse(
        request, "admin/agent_edit.html",
        {"request": request, "me": me, "a": a,
         "modules": AGENT_MODULES, "templates": AGENT_TEMPLATES,
         "selected": agent_modules(a.permissions), "err": "",
         "cust_n": cust_n, "dev_n": dev_n,
         "public_host": request.headers.get("host", "")},
    )


@router.post("/agents/{aid}")
@super_required
def agent_edit_submit(
    request: Request,
    aid: int,
    name: str = Form(""),
    remark: str = Form(""),
    password: str = Form(""),
    agent_code: str = Form(""),
    modules: list[str] = Form([]),
    db: Session = Depends(get_db),
):
    me = current_admin(request)
    a = (db.query(Admin).filter(Admin.id == aid).filter(Admin.role == "agent").first())
    if not a:
        return RedirectResponse("/cyw800/agents", status_code=302)

    # 自定义地址前缀：填了就换，留空保持现状
    code_msg = ""
    new_code = _norm_agent_code(agent_code)
    if new_code and new_code != (a.agent_code or ""):
        code_msg = _check_agent_code(db, new_code, exclude_id=a.id)
        if code_msg:
            return RedirectResponse(
                f"/cyw800/agents/{aid}?err=" + urllib.parse.quote(code_msg),
                status_code=303)
        a.agent_code = new_code

    a.name = name.strip() or a.name
    a.remark = remark.strip() or None
    a.permissions = build_permissions(modules)
    if password.strip():
        if len(password.strip()) < 6:
            return RedirectResponse(
                f"/cyw800/agents/{aid}?err=" + urllib.parse.quote("新密码至少 6 位"),
                status_code=303)
        a.password_hash = hash_password(password.strip())

    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="update_agent",
                    target=str(a.id),
                    detail=f"modules={','.join(modules)}"
                           + (", pwd_reset=1" if password.strip() else "")
                           + (f", code={a.agent_code}" if new_code else ""),
                    ip=request.client.host if request.client else None))
    db.commit()
    extra = f"，客户登录地址已改为 /a/{a.agent_code}/client/login" if new_code else ""
    url = f"/cyw800/agents?ok={urllib.parse.quote(f'代理「{a.name}」已更新' + extra)}"
    return RedirectResponse(url, status_code=303)


@router.post("/agents/{aid}/toggle-active")
@super_required
def agent_toggle_active(request: Request, aid: int, db: Session = Depends(get_db)):
    me = current_admin(request)
    a = (db.query(Admin).filter(Admin.id == aid).filter(Admin.role == "agent").first())
    if not a:
        return RedirectResponse("/cyw800/agents", status_code=302)
    a.is_active = not bool(a.is_active)
    db.add(AuditLog(actor_type="admin", actor_id=me["id"],
                    action="agent_enable" if a.is_active else "agent_disable",
                    target=str(a.id),
                    ip=request.client.host if request.client else None))
    db.commit()
    msg = f"代理「{a.name}」已{'启用' if a.is_active else '停用'}"
    return RedirectResponse(f"/cyw800/agents?ok={urllib.parse.quote(msg)}", status_code=303)


@router.post("/agents/{aid}/reset-code")
@super_required
def agent_reset_code(request: Request, aid: int, db: Session = Depends(get_db)):
    """换一个客户登录地址前缀（旧链接立刻失效）"""
    me = current_admin(request)
    a = (db.query(Admin).filter(Admin.id == aid).filter(Admin.role == "agent").first())
    if not a:
        return RedirectResponse("/cyw800/agents", status_code=302)
    a.agent_code = _gen_agent_code(db, exclude_id=a.id)
    db.add(AuditLog(actor_type="admin", actor_id=me["id"], action="reset_agent_code",
                    target=str(a.id), detail=f"new_code={a.agent_code}",
                    ip=request.client.host if request.client else None))
    db.commit()
    msg = f"已换新地址前缀 /a/{a.agent_code}/（旧链接已失效，请重新发给代理）"
    return RedirectResponse(f"/cyw800/agents?ok={urllib.parse.quote(msg)}", status_code=303)


@router.get("/agents/{aid}/customers", response_class=HTMLResponse)
@super_required
def agent_customers(request: Request, aid: int, db: Session = Depends(get_db)):
    """总后台查看某代理名下的客户与设备（只读排查用）"""
    me = current_admin(request)
    a = (db.query(Admin).filter(Admin.id == aid).filter(Admin.role == "agent").first())
    if not a:
        return RedirectResponse("/cyw800/agents", status_code=302)
    customers = (db.query(Customer).filter(Customer.agent_id == aid)
                 .order_by(desc(Customer.id)).limit(500).all())
    devices = (db.query(Device).filter(Device.agent_id == aid)
               .order_by(desc(Device.id)).limit(500).all())
    cmap = {c.id: c for c in customers}
    from datetime import datetime as _dt
    return request.app.state.templates.TemplateResponse(
        request, "admin/agent_customers.html",
        {"request": request, "me": me, "a": a, "customers": customers,
         "devices": devices, "cmap": cmap, "now": _dt.utcnow()},
    )

