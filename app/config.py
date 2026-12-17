"""应用配置"""
import os
from pathlib import Path
from pydantic_settings import BaseSettings

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    # 应用
    app_name: str = "凡越AI直播卖货机器人"
    app_version: str = "0.1.0"
    debug: bool = True

    # 服务
    host: str = "0.0.0.0"
    port: int = 8000

    # 数据库 (SQLite)
    database_url: str = f"sqlite:///{BASE_DIR / 'data' / 'app.db'}"

    # Session 密钥
    # 从环境变量读取；未配置时为空字符串（生产必须显式配置 FANYUE_SECRET_KEY）
    secret_key: str = os.getenv("FANYUE_SECRET_KEY", "")
    session_cookie_name: str = "fanyue_session"
    session_max_age: int = 7 * 24 * 3600  # 7 天

    # 内部进程间共享密钥（8000 主进程 ↔ 8888 barrage 进程）
    # 必须显式配置；为空时 /internal/xiaozhi/speak 拒绝所有请求
    internal_token: str = ""

    # 公网访问基地址（下发给设备固件的 WS / 控制通道 / 绑定页链接都用它拼）
    # 部署时改成自己的域名，如 https://ai.example.com；未配置时为占位域名
    public_base: str = "https://example.com"

    # 8000 主进程 URL（8888 barrage 进程用这个调主进程的内部接口）
    # 生产：8000 在容器内监听 127.0.0.1:8000，8888 同容器访问用 127.0.0.1
    main_api_base: str = "http://127.0.0.1:8000"

    # 初始管理员（首次启动时建表用）
    # 账号默认 admin；密码必须通过环境变量 FANYUE_INIT_ADMIN_PASSWORD 显式设置，
    # 未设置时不会自动创建管理员（避免公开仓库携带可用的默认口令）。
    init_admin_username: str = "admin"
    init_admin_password: str = ""

    class Config:
        env_file = ".env"
        env_prefix = "FANYUE_"


settings = Settings()
