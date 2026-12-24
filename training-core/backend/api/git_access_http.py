"""Bodyless internal authentication callback. Never handles Git pack bytes."""
from src.plugin_sdk.response import empty_response
from ..services.git_access_http import password,authorize


def authenticate_git_http(request):
    try:
        secret=password(str(request.headers.get("Authorization") or ""))
        user=authorize(secret,authority=str(request.headers.get("X-Original-Host") or ""),
            uri=str(request.headers.get("X-Original-URI") or ""),
            method=str(request.headers.get("X-Original-Method") or ""))
        return empty_response(status=204,headers={"X-Tenon-Git-User-Id":str(user)})
    except Exception:
        # No secret or remote response details are returned or logged.
        return empty_response(status=403)
