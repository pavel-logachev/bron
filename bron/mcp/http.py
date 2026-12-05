"""HTTP-вход MCP бизнеса: POST JSON-RPC, ответ JSON (Streamable HTTP без потока)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from bron.mcp.server import BusinessMcp

router = APIRouter()
SESSION_HEADER = "Mcp-Session-Id"


def mcp_of(request: Request) -> BusinessMcp:
    return request.app.state.services.mcp


@router.post("/t/{slug}/mcp")
async def mcp_post(request: Request, slug: str) -> Response:
    try:
        payload: Any = await request.json()
    except ValueError:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Некорректный JSON"}}, 400
        )
    session_id = request.headers.get(SESSION_HEADER)
    server = mcp_of(request)
    batch = isinstance(payload, list)
    replies = []
    for message in payload if batch else [payload]:
        if not isinstance(message, dict):
            replies.append(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Ожидался объект"}}
            )
            continue
        reply, session_id = await server.handle(slug, message, session_id)
        if reply is not None:
            replies.append(reply)
    headers = {SESSION_HEADER: session_id} if session_id else {}
    if not replies:
        return Response(status_code=202, headers=headers)
    return JSONResponse(replies if batch else replies[0], headers=headers)


@router.get("/t/{slug}/mcp")
def mcp_get(slug: str) -> Response:
    # Сервер не шлет уведомлений по своей инициативе, поток SSE не нужен.
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("/t/{slug}/mcp")
def mcp_delete(slug: str) -> Response:
    return Response(status_code=200)
