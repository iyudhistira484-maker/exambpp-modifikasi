"""API lokal (FastAPI + uvicorn) untuk dashboard & pengaturan.

Bind 127.0.0.1 dengan port acak. Endpoint: /start, /stop, /state, /trades,
/settings, /test-connection, plus /ws untuk update realtime.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from uvicorn import Config as UvicornConfig, Server as UvicornServer

log = logging.getLogger("cello.api")

UI_DIR = Path(__file__).resolve().parent / "ui"


# ---------------------------------------------------------------------------
# Payload pengaturan
# ---------------------------------------------------------------------------

class SettingsIn(BaseModel):
    mode: str | None = None
    platform: str | None = None
    email: str | None = None
    password: str | None = None  # "" / None = tidak diubah
    wallet_type: str | None = None
    asset_ric: str | None = None
    interval_seconds: int | None = None
    expiry_strategy: str | None = None
    base_stake: int | None = None
    martingale_multiplier: float | None = None
    max_martingale_steps: int | None = None
    max_trades_per_session: int | None = None
    daily_stop_loss_pct: float | None = None
    daily_target_profit_pct: float | None = None
    min_confidence: float | None = None
    cooldown_seconds: int | None = None
    max_consecutive_losses: int | None = None
    entry_offset_ms: int | None = None
    payout_pct: float | None = None
    autostart: bool | None = None
    minimize_to_tray: bool | None = None

    model_config = {"extra": "ignore"}


class WSBroadcast:
    """Fan-out snapshot ke seluruh klien WebSocket."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def _safe_send(self, ws: WebSocket, snap: dict) -> None:
        try:
            await ws.send_json(snap)
        except Exception:
            self.clients.discard(ws)

    def push(self, snap: dict) -> None:
        for ws in list(self.clients):
            try:
                asyncio.get_event_loop().create_task(self._safe_send(ws, snap))
            except RuntimeError:
                pass


def build_app(ctx: Any) -> FastAPI:
    app = FastAPI(title="Cello Trading", docs_url=None, redoc_url=None)
    broadcaster = WSBroadcast()
    ctx.add_listener(broadcaster.push)

    app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")

    # -- halaman -----------------------------------------------------------
    @app.get("/", response_class=FileResponse)
    async def dashboard_page():
        return FileResponse(str(UI_DIR / "dashboard.html"))

    @app.get("/settings", response_class=FileResponse)
    async def settings_page():
        return FileResponse(str(UI_DIR / "settings.html"))

    # -- endpoint inti ------------------------------------------------------
    @app.post("/start")
    async def start():
        if ctx.start_fn is None:
            raise HTTPException(503, "start tidak tersedia")
        return await ctx.start_fn()

    @app.post("/stop")
    async def stop():
        if ctx.stop_fn is None:
            raise HTTPException(503, "stop tidak tersedia")
        return await ctx.stop_fn()

    @app.get("/state")
    async def state():
        snap = ctx.snapshot()
        snap["settings"] = ctx.config.redacted_dict()
        snap["config_complete"] = ctx.config.is_complete()
        return JSONResponse(snap)

    @app.get("/trades")
    async def trades(limit: int = 10):
        return JSONResponse(ctx.store.recent_trades(max(1, min(100, limit))))

    @app.post("/settings")
    async def save_settings(payload: SettingsIn):
        from app.config import AppConfig, save_config

        data = ctx.config.model_dump()
        updates = payload.model_dump(exclude_none=True)
        if "password" in updates and not updates["password"]:
            updates.pop("password")
        data.update(updates)
        try:
            new_cfg = AppConfig(**data)
        except Exception as exc:
            raise HTTPException(400, f"konfigurasi tidak valid: {exc}") from exc
        save_config(new_cfg)
        was_running = bool(getattr(ctx, "running", False))
        changed = new_cfg.model_dump() != ctx.config.model_dump()
        ctx.config = new_cfg
        if getattr(ctx, "on_config_change", None) is not None:
            try:
                ctx.on_config_change(new_cfg)
            except Exception:
                pass
        ctx.emit()
        return JSONResponse({
            "ok": True,
            "settings": new_cfg.redacted_dict(),
            "session_stopped": bool(was_running and changed),
        })

    @app.post("/test-connection")
    async def test_connection():
        if ctx.test_fn is None:
            raise HTTPException(503, "test-connection tidak tersedia")
        return await ctx.test_fn()

    # -- websocket ----------------------------------------------------------
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        broadcaster.clients.add(ws)
        try:
            await ws.send_json(ctx.snapshot())
            while True:
                await ws.receive_text()  # keep-alive; update dikirim via push
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            broadcaster.clients.discard(ws)

    # -- push berkala (progress bar bid berjalan) ---------------------------
    @app.on_event("startup")
    async def _periodic_push():
        async def loop():
            while True:
                await asyncio.sleep(1.0)
                if broadcaster.clients:
                    broadcaster.push(ctx.snapshot())
        asyncio.get_event_loop().create_task(loop())

    return app


async def serve(ctx: Any, host: str = "127.0.0.1", port: int = 0) -> int:
    """Jalankan uvicorn di event loop berjalan. Return port aktual."""
    loop = asyncio.get_running_loop()
    app = build_app(ctx)
    config = UvicornConfig(app, host=host, port=port, log_level="warning")
    server = UvicornServer(config)
    task = loop.create_task(server.serve())
    for _ in range(300):
        if server.started:
            break
        await asyncio.sleep(0.02)
    if not server.started:
        raise RuntimeError("server API gagal start")
    actual_port = port
    for s in server.servers:
        for sock in s.sockets:
            actual_port = sock.getsockname()[1]
    log.info("API berjalan di http://%s:%d", host, actual_port)
    ctx._api_task = task  # keep reference
    return actual_port
