import os
from .base import *

DEBUG = True
ALLOWED_HOSTS = ["*"]

# Local development: default to console email backend unless EMAIL_BACKEND is explicitly configured.
EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")

# Cache: use Redis when explicitly enabled (e.g., Docker Compose multi-worker dev),
# otherwise fall back to LocMemCache for local dev and pytest without a Redis daemon.
if os.environ.get("USE_REDIS_CACHE", "").lower() in ("1", "true", "yes"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": env("REDIS_URL"),
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "tci-dev-cache",
        }
    }

# Execute Celery tasks eagerly in local dev/pytest unless explicitly overridden
# (e.g., docker-compose sets CELERY_TASK_ALWAYS_EAGER=False so tci_celery runs them).
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=True)
CELERY_TASK_EAGER_PROPAGATES = env.bool("CELERY_TASK_EAGER_PROPAGATES", default=True)

