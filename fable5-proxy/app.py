#!/usr/bin/env python3
"""Fable 5 SigV4 代理：对内暴露 Anthropic Messages 接口，对外用
AnthropicBedrockMantle(SigV4) 转发到 Bedrock Mantle。
- 认证走 AWS 默认凭据链（EKS = IRSA）。绝不要设 AWS_BEARER_TOKEN_BEDROCK（Mantle 会 401）。
- 模型强制 anthropic.claude-fable-5（无 us. 前缀）。thinking 常开，disabled 会被剥离。"""
import os
from anthropic import AnthropicBedrockMantle, APIStatusError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

REGION = os.getenv("AWS_REGION", "us-east-1")
MODEL = os.getenv("MANTLE_MODEL", "anthropic.claude-fable-5")
KNOWN = {"messages", "system", "max_tokens", "metadata", "stop_sequences",
         "temperature", "top_p", "top_k", "tools", "tool_choice", "thinking"}

app = FastAPI()
client = AnthropicBedrockMantle(aws_region=REGION)


@app.get("/healthz")
def healthz():
    return {"ok": True, "model": MODEL, "region": REGION}


def _split(payload: dict):
    payload.pop("model", None)
    payload.pop("stream", None)
    th = payload.get("thinking")
    if isinstance(th, dict) and th.get("type") == "disabled":
        payload.pop("thinking")
    kwargs = {k: v for k, v in payload.items() if k in KNOWN}
    extra = {k: v for k, v in payload.items() if k not in KNOWN}
    return kwargs, extra


@app.post("/{path:path}")
async def messages(path: str, request: Request):
    if not path.rstrip("/").endswith("messages"):
        return JSONResponse({"error": f"unsupported path: /{path}"}, status_code=404)
    payload = await request.json()
    is_stream = bool(payload.get("stream", False))
    kwargs, extra = _split(payload)
    try:
        if is_stream:
            def gen():
                with client.messages.stream(model=MODEL, extra_body=extra, **kwargs) as s:
                    for event in s:
                        yield f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        msg = client.messages.create(model=MODEL, extra_body=extra, **kwargs)
        return Response(content=msg.model_dump_json(), media_type="application/json")
    except APIStatusError as e:
        return Response(content=e.response.text, status_code=e.status_code,
                        media_type="application/json")
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": type(e).__name__, "detail": str(e)}, status_code=500)
