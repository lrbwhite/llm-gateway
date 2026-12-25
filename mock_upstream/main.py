import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("mock-upstream")

app = FastAPI(title="Mock Upstream", version="0.1.0")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """OpenAI 兼容的 mock 上游，返回确定性 usage 便于断言。

    故障注入（供测试与 M2 熔断切换使用，不依赖外部服务）：
    - 模型名以 mock-fail 开头：固定返回 500
    - 模型名以 mock-slow 开头：固定睡眠 MOCK_SLOW_SECONDS（默认 5 秒）后返回（用于测首字节/非流式超时）
    - 模型名以 mock-cut 开头：stream=true 时先吐出 2 个分片再抛出异常硬断连接（模拟流中途断流，不重试）
    - 环境变量 MOCK_STREAM_CHUNK_DELAY_MS：流式相邻分片间隔（默认 20ms）
    - 环境变量 MOCK_DELAY_MS：正常请求的固定附加延迟（毫秒）
    - 环境变量 MOCK_ERROR_RATE：正常请求的随机错误率（0~1，压测用）
    """
    import asyncio
    import random

    body = await request.json()
    model = body.get("model", "")

    if model.startswith("mock-fail"):
        return JSONResponse(
            {"error": {"message": "injected upstream 500", "type": "server_error"}},
            status_code=500,
        )

    if model.startswith("mock-slow"):
        await asyncio.sleep(float(os.getenv("MOCK_SLOW_SECONDS", "5")))

    delay_ms = float(os.getenv("MOCK_DELAY_MS", "0"))
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000)

    error_rate = float(os.getenv("MOCK_ERROR_RATE", "0"))
    if error_rate > 0 and random.random() < error_rate:
        return JSONResponse(
            {"error": {"message": "random injected error", "type": "server_error"}},
            status_code=500,
        )

    messages = body.get("messages", [])
    last_content = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            last_content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            break

    reply = f"echo: {last_content[:80]}"
    # 粗略估算：4 字符约 1 token，确定性可预测即可
    prompt_chars = sum(
        len(m.get("content", "")) for m in messages if isinstance(m.get("content"), str)
    )
    prompt_tokens = max(1, prompt_chars // 4)
    max_tokens = body.get("max_tokens")
    completion_tokens = max(1, len(reply) // 4)
    if max_tokens is not None:
        completion_tokens = max(1, min(completion_tokens, int(max_tokens)))

    if body.get("stream"):
        from fastapi.responses import StreamingResponse

        chunk_delay_ms = float(os.getenv("MOCK_STREAM_CHUNK_DELAY_MS", "20"))
        # 把回复拆成多片，模拟真实 token 流；客户端断连/断流时可按已收到分片估算 token
        step = 4
        pieces = [reply[i : i + step] for i in range(0, len(reply), step)] or [""]
        cut_midway = model.startswith("mock-cut")
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        def make_chunk(delta: dict, finish_reason=None, usage: dict | None = None) -> str:
            payload = {
                "id": "chatcmpl-mock",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }
            if usage is not None:
                payload["usage"] = usage
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        async def sse():
            for idx, piece in enumerate(pieces):
                if cut_midway and idx >= 2:
                    # 已发出 2 片后抛异常，uvicorn 会直接关闭底层 TCP 连接而不正常收尾
                    raise RuntimeError("injected mid-stream cut")
                delta = {"content": piece}
                if idx == 0:
                    delta = {"role": "assistant", **delta}
                finish = "stop" if idx == len(pieces) - 1 and not cut_midway else None
                yield make_chunk(delta, finish_reason=finish)
                if chunk_delay_ms > 0:
                    await asyncio.sleep(chunk_delay_ms / 1000)

            if include_usage:
                # OpenAI 兼容：include_usage 时末尾补一个 choices 为空、带精确 usage 的 chunk
                usage = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                }
                yield (
                    f'data: {json.dumps({"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": 0, "model": model, "choices": [], "usage": usage}, ensure_ascii=False)}\n\n'
                )
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream")

    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
