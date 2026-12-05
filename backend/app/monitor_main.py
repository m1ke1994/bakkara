"""Dedicated production monitoring API, with no wager execution or strategy changes."""
from contextlib import asynccontextmanager
import asyncio
import logging
import os

from fastapi import FastAPI, HTTPException, Request, Response, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import dashboard_auth
from .browser import browser_service
from .config import settings
from .monitor_archive import initialize_archive_indexes, read_archive
from .monitor_supervisor import MonitorSupervisor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def env_int(key, default, minimum):
    return max(minimum, int(os.getenv(key, str(default))))


# The legacy browser can capture cards independently of the betting/strategy
# engine. Never attach a LIVE engine in this dedicated production entry point.
browser_service.monitor_only = True
browser_service.store.monitor_only = True
browser_service.cycle_engine = None
supervisor = MonitorSupervisor(
    browser_service, lambda: read_archive(settings.observation_db),
    stale=env_int("BAKKARA_MONITOR_STALE_SECONDS", 300, 180),
    recycle=env_int("BAKKARA_BROWSER_RECYCLE_SECONDS", 1800, 300),
    process_limit=env_int("BAKKARA_CHROMIUM_PROCESS_LIMIT", 25, 1),
    memory_mib=env_int("BAKKARA_BROWSER_MEMORY_LIMIT_MIB", 3072, 128),
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not settings.public_read_only:
        raise RuntimeError("Monitoring entry point requires BAKKARA_PUBLIC_READ_ONLY=1")
    if not settings.target_url:
        raise RuntimeError("TARGET_URL is required")
    dashboard_auth.validate()
    await asyncio.to_thread(initialize_archive_indexes, settings.observation_db)
    # Reset only the current mode, never delete prior attempts or observations.
    await asyncio.to_thread(browser_service.live_bets.mode, "DEMO")
    supervisor.task = asyncio.create_task(supervisor.run(), name="monitor-supervisor")
    try:
        yield
    finally:
        await supervisor.shutdown()


app = FastAPI(title="Bakkara — read-only monitor", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=[settings.frontend_origin],
                   allow_credentials=True, allow_methods=["GET", "POST"], allow_headers=["*"])


@app.middleware("http")
async def protect_dashboard_api(request: Request, call_next):
    if not dashboard_auth.enabled() or request.method == "OPTIONS":
        return await call_next(request)
    public = {"/api/health", "/api/auth/me", "/api/auth/login", "/api/auth/logout"}
    if request.url.path not in public and not dashboard_auth.verify(request.cookies.get(dashboard_auth.COOKIE)):
        return JSONResponse({"detail": "Требуется вход"}, status_code=401)
    if request.method not in ("GET", "HEAD"):
        if request.headers.get("origin") != settings.public_origin.rstrip("/"):
            return JSONResponse({"detail": "Недопустимый источник запроса"}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


class LoginInput(BaseModel):
    email: str
    password: str


@app.get("/api/auth/me")
async def dashboard_me(request: Request):
    if not dashboard_auth.enabled():
        return {"required": False, "authenticated": True, "email": None}
    email = dashboard_auth.verify(request.cookies.get(dashboard_auth.COOKIE))
    return {"required": True, "authenticated": bool(email), "email": email}


@app.post("/api/auth/login")
async def dashboard_login(credentials: LoginInput, response: Response, request: Request):
    if not dashboard_auth.enabled():
        raise HTTPException(409, "Авторизация в панели отключена")
    ip = request.client.host if request.client else "unknown"
    if not dashboard_auth.login_allowed(ip):
        raise HTTPException(429, "Слишком много попыток входа")
    email = await asyncio.to_thread(dashboard_auth.authenticate, credentials.email, credentials.password)
    if email is None:
        dashboard_auth.login_failed(ip)
        raise HTTPException(401, "Неверный логин или пароль")
    dashboard_auth.login_succeeded(ip)
    response.set_cookie(dashboard_auth.COOKIE, dashboard_auth.issue(email),
                        max_age=dashboard_auth.MAX_AGE, path="/", secure=True,
                        httponly=True, samesite="strict")
    return {"required": True, "authenticated": True, "email": email}


@app.post("/api/auth/logout")
async def dashboard_logout(response: Response):
    response.delete_cookie(dashboard_auth.COOKIE, path="/", secure=True,
                           httponly=True, samesite="strict")
    return {"required": True, "authenticated": False}


@app.get("/api/health")
async def health():
    ok = supervisor.healthy()
    return JSONResponse({"ok": ok, "status": supervisor.status}, status_code=200 if ok else 503)


@app.get("/api/state")
async def state():
    archive = supervisor.archive
    stats = {k: v for k, v in archive.items() if k != "recent"} if archive is not None else None
    current = browser_service.current_observation or {}
    return {"monitor": supervisor.snapshot(), "statistics": stats,
            "current": {"round_number": current.get("round_number"),
                        "game_id": current.get("game_id"),
                        "phase": browser_service.observation_phase},
            "strategy": "second_player_card", "public_read_only": True}


@app.get("/api/history")
async def history(offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100)):
    if offset == 0:
        result = supervisor.archive
        if result is None:
            raise HTTPException(503, "История ещё загружается")
    else:
        result = await asyncio.to_thread(read_archive, settings.observation_db, limit, offset)
    return {"items": result["recent"][:limit], "total": result["confirmed_games"],
            "offset": offset, "limit": limit}
