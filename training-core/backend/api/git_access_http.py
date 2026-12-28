"""无请求体的 Git 内部鉴权回调，绝不处理 Git pack 字节流。"""
from src.plugin_sdk.response import empty_response
from ..services.git_access_http import password,authorize


def authenticate_git_http(request):
    """校验 Git HTTP 请求的共享密钥，返回 Git 用户 ID 供反向代理透传。"""
    try:
        secret=password(str(request.headers.get("Authorization") or ""))
        user=authorize(secret,authority=str(request.headers.get("X-Original-Host") or ""),
            uri=str(request.headers.get("X-Original-URI") or ""),
            method=str(request.headers.get("X-Original-Method") or ""))
        return empty_response(status=204,headers={"X-Tenon-Git-User-Id":str(user)})
    except Exception:
        # 不返回也不记录密钥与远端响应细节
        return empty_response(status=403)
