from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用配置，统一从环境变量或 .env 读取，代码中不硬编码地址。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "llm-gateway"
    app_env: str = "dev"
    log_level: str = "INFO"

    # 本地开发默认连 compose 暴露到宿主机的端口。
    # 本机 3306、3307 已被其他 MySQL 占用，MySQL 映射到 13306；容器内互连由 compose 环境变量覆盖。
    database_url: str = (
        "mysql+aiomysql://gateway:gateway@127.0.0.1:13306/gateway?charset=utf8mb4"
    )
    redis_url: str = "redis://127.0.0.1:6379/0"
    mock_upstream_url: str = "http://127.0.0.1:8001"

    # JWT 给管理面「人」用；API Key 给调用推理接口的「程序」用，两套分开。
    # 生产环境必须通过 JWT_SECRET 环境变量覆盖默认值。
    jwt_secret: str = "dev-only-secret-change-me-in-production-32bytes"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 120

    # 启动时自动初始化的管理员账号（若不存在则创建）
    admin_username: str = "admin"
    admin_password: str = "admin123456"

    # 上游非流式整体超时 / 流式首字节超时（秒），超时接入状态机 timeout
    upstream_timeout_seconds: float = 60.0
    # 流式进入 streaming 后，相邻两个 chunk 之间的最大空闲等待（秒）
    upstream_stream_idle_timeout_seconds: float = 15.0

    # 熔断器：连续失败达到阈值后打开，冷却指定秒数后进入半开放行探测
    circuit_failure_threshold: int = 5
    circuit_recovery_timeout_seconds: float = 30.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
