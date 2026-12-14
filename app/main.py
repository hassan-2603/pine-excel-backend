from __future__ import annotations

from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router as api_router
from app.config import get_settings
from app.database.session import create_all_tables, get_session_factory, init_engine
from app.security.encryption import CredentialCipher
from app.services.trading_engine import TradingEngine
from app.websocket.hub import DashboardWebSocketHub


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    init_engine(settings.database_url)
    await create_all_tables()

    ws_hub = DashboardWebSocketHub()
    cipher = CredentialCipher(settings.credential_encryption_key)
    engine = TradingEngine(session_factory=get_session_factory(), ws_hub=ws_hub)
    await engine.startup(cipher=cipher)

    app.state.ws_hub = ws_hub
    app.state.cipher = cipher
    app.state.trading_engine = engine
    yield
    await engine.stop_background_tasks()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_router)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok", "live_trading_enabled": settings.live_trading_enabled}

    @app.websocket("/ws/live")
    async def websocket_endpoint(ws: WebSocket):
        hub: DashboardWebSocketHub = app.state.ws_hub
        await hub.connect(ws)
        try:
            while True:
                # Keepalive / ignore client pings
                await ws.receive_text()
        except WebSocketDisconnect:
            await hub.disconnect(ws)

    return app


app = create_app()
