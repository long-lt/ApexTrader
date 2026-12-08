from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import HTMLResponse

from app.config import Settings
from app.storage import Store


def create_api(settings: Settings, store: Store) -> FastAPI:
    app = FastAPI(title="ApexTrader", version="0.2.0", docs_url="/api/docs")
    router = APIRouter(prefix="/api")

    @router.get("/status")
    async def status() -> dict:
        return {
            "app": "ApexTrader",
            "version": "0.2.0",
            "environment": "DEMO",
            "trading_enabled": settings.orders_allowed,
            "state": store.get_state("trading_state", "RUNNING"),
            "symbols": settings.symbol_list,
            "tracked_positions": len(store.open_positions()),
            "tracked_stop_risk": str(store.total_open_stop_risk()),
        }

    @router.get("/derivatives")
    async def derivatives() -> list[dict]:
        return store.latest_derivatives_snapshots()

    @router.get("/events")
    async def events(limit: int = 100) -> list[dict]:
        return store.recent_events(max(1, min(limit, 500)))

    app.include_router(router)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def dashboard() -> str:
        return (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")

    return app
