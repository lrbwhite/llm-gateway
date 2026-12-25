from redis.asyncio import Redis, from_url

from app.config import get_settings

# decode_responses=True：读出来直接是 str，不用到处手动 decode。
# 连接与读写超时限制在 2 秒，Redis 不可用时快速失败。
redis_client: Redis = from_url(
    get_settings().redis_url,
    decode_responses=True,
    socket_connect_timeout=2,
    socket_timeout=2,
)
