"""Read-only health check of the local AdsPower bridge prerequisites."""

import asyncio

import httpx

from adspower_bridge import AdsPowerLocal, cabinets
from app.config import get_settings


async def main() -> None:
    settings = get_settings()
    print("capture_configured", bool(settings.enable_internal_wb_capture and settings.wb_internal_bridge_secret))
    targets = cabinets("all")
    print("profile_bindings_configured", [item.account_id for item in targets])
    if not settings.wb_internal_bridge_secret:
        return
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8812", timeout=8) as client:
        response = await client.get("/api/internal-wb/status", headers={
            "x-wb-bridge-secret": settings.wb_internal_bridge_secret,
        })
        print("crm_bridge_status_http", response.status_code)
        if response.status_code == 200:
            paired = {row.get("account_id") for row in response.json().get("accounts", [])}
            print("accounts_paired", [item.account_id for item in targets if item.account_id in paired])
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key, headless=settings.adspower_start_headless)
    for cabinet in targets:
        try:
            endpoint = await ads.endpoint(cabinet.profile_id)
            print("profile_active", cabinet.account_id, bool(endpoint))
        except Exception as exc:
            print("profile_check_error", cabinet.account_id, type(exc).__name__)


if __name__ == "__main__":
    asyncio.run(main())
