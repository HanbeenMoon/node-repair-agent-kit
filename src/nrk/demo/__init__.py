"""Local-only owner console and a narrowly scoped public helper surface."""
import argparse
import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .service import Demo

WEB = Path(__file__).with_name("web")
LOG = logging.getLogger("nrk.demo")
REFRESH_SECONDS = 1.0


def create_app(port=8780, public_url=None, plugin_config=None):
    local = f"http://127.0.0.1:{port}"
    public = urlsplit(public_url or "")
    if public_url and (public.scheme not in ("http", "https") or not public.hostname
                       or public.username is not None or public.path not in ("", "/")
                       or public.query or public.fragment or public.hostname in ("localhost", "127.0.0.1")):
        raise ValueError("공유 주소에는 외부 도메인만 입력하세요.")
    demo = Demo((public_url or local).rstrip("/"), plugin_config)
    login = secrets.token_urlsafe(32)
    owner = secrets.token_urlsafe(32)
    lock = asyncio.Lock()
    stop = asyncio.Event()

    async def refresher():
        # Re-read the nodes about once a second so an open page changes without clicks.
        # A running action holds the lock and pushes its own state through event().
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), REFRESH_SECONDS)
            except TimeoutError:
                pass
            if stop.is_set() or lock.locked():
                continue
            async with lock:
                try:
                    await run_in_threadpool(demo.refresh)
                except Exception as exc:  # keep refreshing; the next read may succeed
                    LOG.warning("live refresh failed: %s", type(exc).__name__)

    @asynccontextmanager
    async def lifespan(app):
        task = None
        try:
            await run_in_threadpool(demo.reset)
            print(f"시험용 노드 · {local}/login/{login}", flush=True)
            print(f"플러그인 설정 · NRK_CONFIG={demo.plugin.config}", flush=True)
            task = asyncio.create_task(refresher())
            yield
        finally:
            stop.set()
            if task is not None:
                await task
            await run_in_threadpool(demo.close)

    async def page(request):
        nonlocal login
        if "login" in request.path_params:
            if not login or login != request.path_params["login"]:
                raise HTTPException(404)
            login = None
            response = RedirectResponse("/", 303)
            response.set_cookie("nrk_owner", owner, httponly=True, samesite="strict")
            return response
        # The page holds no case data. Every /api/h/* call checks the token.
        return FileResponse(WEB / "index.html")

    async def api(request):
        params = request.path_params
        data = {}
        if request.method == "POST":
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 4096:
                    raise HTTPException(413)
                raw.extend(chunk)
            try:
                data = json.loads(raw or b"{}")
            except (ValueError, RecursionError):
                raise HTTPException(400)
            if not isinstance(data, dict):
                raise HTTPException(400)
        async with lock:
            try:
                result = await run_in_threadpool(demo.dispatch, request.method, params["action"],
                                                 data, params.get("token"))
            except (KeyError, TypeError, ValueError):
                raise HTTPException(400, "요청 값이나 사건 단계를 확인하세요.") from None
            except (RuntimeError, OSError):
                raise HTTPException(502, "시험 노드 응답을 확인하세요.") from None
            return JSONResponse(result)

    async def events(request):
        async def stream():
            previous = None
            while True:
                current = demo.snapshot
                if current != previous:
                    yield f"data: {current}\n\n"
                    previous = current
                await asyncio.sleep(0.15)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    async def error(request, exc):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    app = Starlette(lifespan=lifespan, exception_handlers={HTTPException: error}, routes=[
        Route("/", page), Route("/login/{login}", page), Route("/h/{token}", page),
        Route("/api/events", events),
        Route("/api/h/{token}/{action}", api, methods=["GET", "POST"]),
        Route("/api/{action:path}", api, methods=["GET", "POST"]),
        Mount("/assets", StaticFiles(directory=WEB)),
    ])
    app.state.demo = demo
    app.state.login_path = f"/login/{login}"

    async def guard(request, call_next):
        host = request.headers.get("host", "").lower()
        path = request.url.path
        if host != f"127.0.0.1:{port}":
            if not public_url or host != public.netloc.lower() or not path.startswith(
                    ("/h/", "/api/h/", "/assets/")):
                return JSONResponse({}, 404)
        if not path.startswith(("/login/", "/h/", "/api/h/", "/assets/")):
            if request.cookies.get("nrk_owner") != owner:
                return JSONResponse({"error": "운영자 로그인이 필요합니다."}, 403)
        origin = local if host == f"127.0.0.1:{port}" else demo.base
        if request.method == "POST" and request.headers.get("origin", origin) != origin:
            return JSONResponse({}, 403)
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                 "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"})
        return response

    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--public-url")
    parser.add_argument("--plugin-config", type=Path,
                        help="AI 도구 플러그인(nrk-mcp)이 읽을 설정 파일 경로")
    args = parser.parse_args()
    plugin = args.plugin_config or Path.home() / ".local/state/nrk-demo" / f"agent-{args.port}.json"
    uvicorn.run(create_app(args.port, args.public_url, plugin), host="127.0.0.1", port=args.port,
                access_log=False, proxy_headers=False, timeout_graceful_shutdown=2)
