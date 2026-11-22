import os
from typing import Optional

from fastapi import APIRouter, Request, Header
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.dependencies import get_settings, get_state
from app.services import yaml_manager, pot, oauth
from app.services.pool_client import get_pool_client

router = APIRouter()
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

@router.get("/tokens", response_class=HTMLResponse)
async def tokens_page(request: Request, hx_request: str | None = Header(default=None)):
    """Render the Tokens & OAuth status dashboard."""
    settings = get_settings()
    state = get_state()
    
    # Read config for current tokens
    try:
        config_data = await yaml_manager.read_config()
        oauth_refresh = yaml_manager.get_nested(config_data, ["plugins", "youtube", "oauth", "refreshToken"])
        pot_token = yaml_manager.get_nested(config_data, ["plugins", "youtube", "pot", "token"])
        pot_visitor = yaml_manager.get_nested(config_data, ["plugins", "youtube", "pot", "visitorData"])
    except Exception:
        oauth_refresh, pot_token, pot_visitor = None, None, None

    context = {
        "pot_token_preview": _mask(pot_token),
        "pot_visitor_preview": _mask(pot_visitor),
        "pot_last_refresh": state.get("pot_last_refresh", "Never"),
        "pot_history": state.get("pot_history", []),
        "pot_auto_refresh": settings.pot_refresh_enabled,
        "pot_interval": settings.pot_refresh_interval_hours,
        "oauth_device_code": state.get("oauth_device_code"),
        "pool_enabled": settings.pool_enabled,
        "pool_status": get_pool_client().status() if settings.pool_enabled else None,
        "oauth_status": "Managed by pool" if settings.pool_enabled else "Active" if oauth_refresh else ("Needs Setup" if state.get("oauth_device_code") else "Unknown"),
    }

    if hx_request:
        return templates.TemplateResponse(request=request, name="partials/tokens_content.html", context=context)

    return templates.TemplateResponse(request=request, name="tokens.html", context=context)


def _mask(value: Optional[str]) -> str:
    """Render a secret as a fixed-width mask + last 4 chars. Never round-trips the value."""
    if not value:
        return "None"
    if len(value) <= 4:
        return "****"
    return f"****{value[-4:]}"


@router.post("/tokens/refresh-pot")
async def manual_pot_refresh(request: Request):
    """Trigger a manual PoToken refresh."""
    try:
        # Inline rather than background — the call takes ~15s and we want
        # the user's success/error feedback to reflect what actually
        # happened, not just "we kicked it off".
        await pot.refresh_and_inject()
        return templates.TemplateResponse(request=request, name="partials/save_success.html", context={"message": "PoToken refreshed live — no restart, players kept playing!"})
    except Exception as e:
        return templates.TemplateResponse(request=request, name="partials/save_error.html", context={"error": f"Refresh failed: {e}"})


@router.post("/tokens/rotate-oauth")
async def manual_oauth_rotate(request: Request):
    """Clear the OAuth refresh token and restart Lavalink so it prints a new
    device code. Use when switching burner accounts or when the existing
    refresh token has been invalidated by Google.
    """
    if get_settings().pool_enabled:
        return templates.TemplateResponse(
            request=request,
            name="partials/save_error.html",
            context={"error": "OAuth is managed by the pool"},
        )
    try:
        await oauth.rotate()
        return templates.TemplateResponse(
            request=request,
            name="partials/save_success.html",
            context={"message": "OAuth cleared. Watch this page — a new device code should appear in ~30s."},
        )
    except Exception as e:
        return templates.TemplateResponse(
            request=request,
            name="partials/save_error.html",
            context={"error": f"OAuth rotation failed: {e}"},
        )

