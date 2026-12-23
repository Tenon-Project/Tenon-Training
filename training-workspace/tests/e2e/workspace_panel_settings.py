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
