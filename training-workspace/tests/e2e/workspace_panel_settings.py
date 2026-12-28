"""工作区面板浏览器 E2E 专用的 Django 配置覆盖模块。

在主配置基础上按环境变量切换 SQLite 数据库路径与 Redis/本地内存缓存后端，
并使用内存 Channel 层，使无外部依赖的端到端用例可独立运行。
"""
import os
from Tenon.settings import *  # noqa: F403

if os.environ.get("SM_E2E_SQLITE_PATH"):
    DATABASES["default"]["NAME"] = os.environ["SM_E2E_SQLITE_PATH"]  # noqa: F405


if os.environ.get("REDIS_URL"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ["REDIS_URL"],
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "workspace-panel-browser-e2e",
        }
    }
CHANNEL_LAYERS = {
    "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
}
STATIC_URL = "/static/"
