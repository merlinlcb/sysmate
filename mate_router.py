"""mate-router (2026-12-01): one OpenAI-compatible endpoint for "Mate" in Open WebUI / Discord that
applies mate's one-heavy-model-at-a-time policy (agent.resolve_lane):

  Strata loaded or busy  -> forward to Strata (:8090), which queues it behind the running request
  otherwise              -> gpt-oss on the GPU via Ollama's OpenAI API (:11434/v1)
  GPU busy / RAM tight   -> wait (inside resolve_lane), CPU lane only with >= 20 GB free, else a
                            short "PC is busy" answer instead of loading another model

Streams are passed through untouched, so tool calls work exactly as with either backend.
Listens on 127.0.0.1:8762 by default; aihub reaches it through desk-tunnel + wake-proxy.

Settings (2026-12-04, Mate Browser mate://models -> "Serve to other apps"): bind address, port and
"require key" live in ~/.config/sysmate/router.json, the API key in ~/.config/sysmate/router-key
(mode 600). Clients on other machines always need `Authorization: Bearer <key>`; clients on this
computer (including SSH tunnels, which arrive from 127.0.0.1) need it only with require_key on.
Key and require_key are re-read per request, so rotating the key needs no restart.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent  # noqa: E402
import model_setup  # noqa: E402

MODEL_ID = model_setup.ROUTER_MODEL_ID
CONF = model_setup.router_conf()
PORT = int(os.environ.get("MATE_ROUTER_PORT") or CONF["port"])
HOST = os.environ.get("MATE_ROUTER_HOST") or CONF["host"]
_LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def _authorized(req: Request) -> bool:
    client = req.client.host if req.client else ""
    if client in _LOOPBACK and not model_setup.router_conf()["require_key"]:
        return True
    key = model_setup.router_key(create=False)
    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else req.headers.get("x-api-key", "").strip()
    return bool(key) and secrets.compare_digest(token.encode(), key.encode())


def _denied():
    return JSONResponse({"error": {"message": "Missing or wrong API key. Use the key from Mate Browser "
                                              "(mate://models, Serve to other apps) as the Bearer token.",
                                   "type": "invalid_request_error", "code": "invalid_api_key"}}, status_code=401)


async def models(req: Request):
    if not _authorized(req):
        return _denied()
    return JSONResponse({"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "mate",
                                                      "created": int(time.time())}]})


def _busy_reply(text: str, stream: bool):
    if not stream:
        return JSONResponse({"id": "busy", "object": "chat.completion", "model": MODEL_ID,
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": text}}]})

    async def gen():
        chunk = {"id": "busy", "object": "chat.completion.chunk", "model": MODEL_ID,
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]}
        yield f"data: {json.dumps(chunk)}\n\n"
        chunk["choices"][0] = {"index": 0, "delta": {}, "finish_reason": "stop"}
        yield f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


async def chat(req: Request):
    if not _authorized(req):
        return _denied()
    try:
        body = await req.json()
    except ValueError:
        return JSONResponse({"error": {"message": "body must be JSON", "type": "invalid_request_error"}},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": {"message": "body must be a JSON object", "type": "invalid_request_error"}},
                            status_code=400)
    stream = bool(body.get("stream"))
    try:
        base, model, extra, why = await agent.resolve_lane("auto")
    except agent.Busy as exc:
        print(f"busy: {exc}", flush=True)
        return _busy_reply(f"(The PC is too busy to start another AI model right now: {exc})", stream)

    if base == agent.STRATA:
        url = f"{agent.STRATA}/v1/chat/completions"
        headers = {"Authorization": "Bearer " + open(agent.STRATA_KEY_FILE).read().strip()}
        body["model"] = agent.STRATA_MODEL
        body.setdefault("reasoning_effort", "low")
    else:
        url = f"{base}/v1/chat/completions"
        headers = {}
        body["model"] = model
        if model.startswith("gpt-oss"):
            body.setdefault("reasoning_effort", "low")
    print(f"route -> {body['model']} ({why})", flush=True)

    client = httpx.AsyncClient(timeout=httpx.Timeout(1800.0, connect=10.0))
    upstream = await client.send(client.build_request("POST", url, json=body, headers=headers), stream=True)
    if not stream:
        data = await upstream.aread()
        await upstream.aclose(); await client.aclose()
        return JSONResponse(json.loads(data or b"{}"), status_code=upstream.status_code)

    async def relay():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
    return StreamingResponse(relay(), status_code=upstream.status_code,
                             media_type=upstream.headers.get("content-type", "text/event-stream"))


app = Starlette(routes=[Route("/v1/models", models), Route("/v1/chat/completions", chat, methods=["POST"]),
                        Route("/health", lambda r: JSONResponse({"ok": True}))])

if __name__ == "__main__":
    if HOST not in ("127.0.0.1", "::1", "localhost"):
        model_setup.router_key()          # never listen beyond this computer without a key
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
