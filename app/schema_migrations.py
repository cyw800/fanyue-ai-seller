# -*- coding: utf-8 -*-
"""需求28/29 幂等库迁移（2026-09-16）

⚠️ 为什么抽成共享模块，而不是各处内联一段 SQL：

1. **两条服务共用一份 SQLite**：8000 主站（app.main）与 8888 旁路（app.services.barrage_listener）
   各自启动时都要能把库升到最新结构（谁先起谁建）。历史上这段迁移一直是"两处各抄一份"，
   属于典型的「改了 A 忘了改 B」高发区（需求22、av96-3 都踩过这个坑）。
   抽成单一实现后，从根上消除"双处不一致"。

2. **可被部署断言真调用**：内联在 lifespan 里的迁移代码没法单独测，
   staging 只能断言"源码里有没有这几行 SQL"（弱验证）。抽成函数后可以真跑：
   删掉新列 → 调用本函数 → 断言列回来了（强验证）。

用法（Session 和 Connection 都支持，两者都有 .execute(text(...))）：
    from app.schema_migrations import ensure_req28_29
    ensure_req28_29(db, logger)          # 8000 用 Session
    ensure_req28_29(conn, _log)          # 8888 用 Connection
"""
from sqlalchemy import text


def _cols(executor, table):
    """取表的现有列名集合（表不存在时返回空集合）。"""
    try:
        rows = executor.execute(text("PRAGMA table_info(%s)" % table)).fetchall()
        return {r[1] for r in rows}
    except Exception:
        return set()


def _log_it(log, msg):
    if log is None:
        return
    try:
        log.info(msg)
    except Exception:
        try:
            log(msg)
        except Exception:
            pass


def ensure_req28_29(executor, log=None):
    """幂等升级：新建 announcement 表 + 补两列每日限时字段。

    返回 dict，值为 True 表示本次**实际新建/新增**了（False = 本来就已存在）。
    """
    done = {
        "announcement": False,
        "compute_code.daily_hours": False,
        "customer.daily_live_limit_hours": False,
    }

    # ---- 需求28：系统公告表（面向客户）----
    try:
        exists = executor.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='announcement'"
        )).fetchone()
        if not exists:
            executor.execute(text("""
                CREATE TABLE announcement (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title VARCHAR(128) NOT NULL,
                    content TEXT NOT NULL,
                    level VARCHAR(16) NOT NULL DEFAULT 'info',
                    is_pinned BOOLEAN NOT NULL DEFAULT 0,
                    is_published BOOLEAN NOT NULL DEFAULT 1,
                    published_at DATETIME NOT NULL,
                    created_by INTEGER,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ix in ("ix_announcement_is_published ON announcement(is_published)",
                       "ix_announcement_published_at ON announcement(published_at)",
                       "ix_announcement_created_by ON announcement(created_by)",
                       "ix_announcement_pub_pin ON announcement(is_published, is_pinned)"):
                executor.execute(text("CREATE INDEX IF NOT EXISTS " + ix))
            done["announcement"] = True
            _log_it(log, "[boot] CREATE TABLE announcement (req28)")
    except Exception as e:
        _log_it(log, "[boot] CREATE TABLE announcement skip: %s" % e)

    # ---- 需求29：算力码每日限时 + 客户账号每日上限 ----
    try:
        cols = _cols(executor, "compute_code")
        if cols and "daily_hours" not in cols:
            executor.execute(text(
                "ALTER TABLE compute_code ADD COLUMN daily_hours INTEGER NOT NULL DEFAULT 0"))
            done["compute_code.daily_hours"] = True
            _log_it(log, "[boot] ALTER compute_code ADD daily_hours (req29 daily limit)")
    except Exception as e:
        _log_it(log, "[boot] ALTER compute_code.daily_hours skip: %s" % e)

    try:
        cols = _cols(executor, "customer")
        if cols and "daily_live_limit_hours" not in cols:
            executor.execute(text(
                "ALTER TABLE customer ADD COLUMN daily_live_limit_hours INTEGER NOT NULL DEFAULT 0"))
            done["customer.daily_live_limit_hours"] = True
            _log_it(log, "[boot] ALTER customer ADD daily_live_limit_hours (req29 daily limit)")
    except Exception as e:
        _log_it(log, "[boot] ALTER customer.daily_live_limit_hours skip: %s" % e)

    return done


def ensure_profit(executor, log=None):
    """幂等升级（利润统计，2026-09-19）：compute_code 补售价列 price_cents。

    与 ensure_req28_29 同哲学：8000 与 8888 共用一份实现，可被部署断言真跑强验证。
    收入口径（后台 /cyw800/profit）：算力码按「激活日」计入收入；0/未填 = 暂不定价。
    """
    done = {"compute_code.price_cents": False}
    try:
        cols = _cols(executor, "compute_code")
        if cols and "price_cents" not in cols:
            executor.execute(text(
                "ALTER TABLE compute_code ADD COLUMN price_cents INTEGER NOT NULL DEFAULT 0"))
            done["compute_code.price_cents"] = True
            _log_it(log, "[boot] ALTER compute_code ADD price_cents (profit)")
    except Exception as e:
        _log_it(log, "[boot] ALTER compute_code.price_cents skip: %s" % e)
    return done
