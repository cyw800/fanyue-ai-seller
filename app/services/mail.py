"""邮件服务（QQ/163 SMTP），未配 SMTP 时 console fallback。

环境变量（兼容新旧两套命名，优先读新版）：
- MAIL_ENABLED=True/False  默认 False（fallback 模式：链接打印到日志）
- MAIL_HOST=smtp.qq.com
- MAIL_PORT=465
- 新版优先：MAIL_USER=your_qq@qq.com  +  MAIL_PASS=qq_auth_code
- 兼容旧版：MAIL_USERNAME=xxx + MAIL_PASSWORD=xxx（docker run 旧指令用此名）
- MAIL_FROM_NAME=凡越AI直播卖货
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

_log = logging.getLogger("mail")


def is_enabled() -> bool:
    """是否启用真实 SMTP 发送"""
    return os.getenv("MAIL_ENABLED", "false").lower() in ("true", "1", "yes")


def _config():
    # 优先新名（MAIL_USER/PASS），兼容旧名（MAIL_USERNAME/PASSWORD）
    user = os.getenv("MAIL_USER") or os.getenv("MAIL_USERNAME", "")
    pwd = os.getenv("MAIL_PASS") or os.getenv("MAIL_PASSWORD", "")
    return {
        "host": os.getenv("MAIL_HOST", "smtp.qq.com"),
        "port": int(os.getenv("MAIL_PORT", "465")),
        "user": user,
        "pass": pwd,
        "from_name": os.getenv("MAIL_FROM_NAME", "凡越AI直播卖货"),
    }


def send_reset_email(to_email: str, reset_url: str, *, customer_phone: str = "") -> bool:
    """发送密码重置邮件。失败不抛异常（重置邮件丢了不影响主流程，但记日志）。"""
    subject = "【凡越AI直播卖货】密码重置"
    body = f"""
    <html><body style="font-family:'Microsoft YaHei',sans-serif;padding:20px;color:#333">
    <h2 style="color:#f56c6c">密码重置请求</h2>
    <p>客户 <strong>{customer_phone}</strong>，我们收到了你的密码重置请求。</p>
    <p>请点击下方链接重置密码（30 分钟内有效）：</p>
    <p style="margin:24px 0">
      <a href="{reset_url}" style="background:#1989fa;color:#fff;padding:12px 24px;border-radius:4px;text-decoration:none">重置密码</a>
    </p>
    <p>或复制链接到浏览器：</p>
    <p style="background:#f5f5f5;padding:12px;border-radius:4px;word-break:break-all">{reset_url}</p>
    <hr style="margin:24px 0;border:none;border-top:1px solid #eee"/>
    <p style="color:#999;font-size:12px">如果不是你本人操作，请忽略本邮件。</p>
    </body></html>
    """.strip()

    if not is_enabled():
        # Fallback 模式：链接打印到日志（开发/测试用）
        _log.warning("=" * 60)
        _log.warning("[mail fallback] 密码重置链接")
        _log.warning(f"  to: {to_email}")
        _log.warning(f"  subject: {subject}")
        _log.warning(f"  reset_url: {reset_url}")
        _log.warning("=" * 60)
        return True

    cfg = _config()
    if not cfg["user"] or not cfg["pass"]:
        _log.error("MAIL_ENABLED=true but MAIL_USER/MAIL_PASS not set, fallback to log")
        _log.warning(f"[mail fallback] {to_email} -> {reset_url}")
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = formataddr((cfg["from_name"], cfg["user"]))
        msg["To"] = to_email
        msg.attach(MIMEText(body, "html", "utf-8"))

        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ctx, timeout=15) as s:
            s.login(cfg["user"], cfg["pass"])
            s.sendmail(cfg["user"], [to_email], msg.as_string())
        _log.info(f"[mail sent] {to_email} ok")
        return True
    except Exception as e:
        _log.exception(f"[mail failed] {to_email}: {e}")
        # 失败也打印 fallback（让用户能从日志找回链接）
        _log.warning(f"[mail fallback] {to_email} -> {reset_url}")
        return False
