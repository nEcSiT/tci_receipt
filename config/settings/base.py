import os
import sys
from pathlib import Path
import environ

BASE_DIR = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(BASE_DIR / "apps"))

env = environ.Env(
    DEBUG=(bool, False),
    SECRET_KEY=(str, ""),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    DATABASE_URL=(str, f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
    REDIS_URL=(str, "redis://localhost:6379/0"),
    SYSTEM_ADMIN_EMAIL=(str, ""),
    SYSTEM_ADMIN_INITIAL_PASSWORD=(str, ""),
    SYSTEM_ADMIN_RECOVERY_EMAIL=(str, ""),
    SYSTEM_ADMIN_RECOVERY_PHONE=(str, ""),
    STORAGE_BACKEND=(str, "local"),
    STORAGE_DIR=(str, str(BASE_DIR / "media")),
    PAYMENT_PROVIDER_BACKEND=(str, "apps.contributions.providers.mock.MockPaymentProvider"),
    SMS_PROVIDER_BACKEND=(str, "apps.notifications.providers.mock.MockSmsProvider"),
    CHURCH_MERCHANT_NUMBERS=(list, ["HLC_MERCHANT", "0240000000", "0550000000"]),
    PAYMENT_WEBHOOK_SECRET=(str, ""),
    USSD_GATEWAY_SECRET=(str, ""),
    USSD_SIMULATE_SUCCESS=(bool, False),
    RECEIPT_ACCESS_TOKEN_MAX_AGE=(int, 86400),
    PUBLIC_APP_URL=(str, "https://portal.tcihlc.org"),
)

env_file = BASE_DIR / ".env"
if env_file.exists():
    environ.Env.read_env(str(env_file))

# Keep the staged portal private until access and upload policy is confirmed.
REQUISITION_PORTAL_ENABLED = env.bool("REQUISITION_PORTAL_ENABLED", default=False)
REQUISITION_ACCESS_MAX_AGE = env.int("REQUISITION_ACCESS_MAX_AGE", default=30 * 86400)
REQUISITION_PRIVATE_STORAGE = Path(
    env("REQUISITION_PRIVATE_STORAGE", default=str(BASE_DIR / "private_requisitions"))
)
REQUISITION_UPLOAD_MAX_BYTES = env.int("REQUISITION_UPLOAD_MAX_BYTES", default=5 * 1024 * 1024)
REQUISITION_UPLOAD_MAX_COUNT = env.int("REQUISITION_UPLOAD_MAX_COUNT", default=10)
REQUISITION_ORDINARY_AMOUNT_THRESHOLD = env.str("REQUISITION_ORDINARY_AMOUNT_THRESHOLD", default="500.00")
PUBLIC_APP_URL = env("PUBLIC_APP_URL", default="https://portal.tcihlc.org").strip().rstrip("/")

SECRET_KEY = env("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY must be configured through deployment environment.")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")
_railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
if _railway_domain and _railway_domain not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_railway_domain)

CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
if _railway_domain and f"https://{_railway_domain}" not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append(f"https://{_railway_domain}")
if PUBLIC_APP_URL.startswith("https://") and PUBLIC_APP_URL.rstrip("/") not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append(PUBLIC_APP_URL.rstrip("/"))

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "anymail",
    # Domain apps (modular monolith)
    "apps.core.apps.CoreConfig",
    "apps.accounts.apps.AccountsConfig",
    "apps.members.apps.MembersConfig",
    "apps.contributions.apps.ContributionsConfig",
    "apps.receipts.apps.ReceiptsConfig",
    "apps.requisitions.apps.RequisitionsConfig",
    "apps.notifications.apps.NotificationsConfig",
    "apps.audit.apps.AuditConfig",
    "apps.reports.apps.ReportsConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.audit.middleware.AuditMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.accounts.context_processors.permissions_context",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": env.db("DATABASE_URL", default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}")
}

AUTH_USER_MODEL = "accounts.User"

# Authentication URLs
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "core:dashboard"
LOGOUT_REDIRECT_URL = "accounts:login"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"] if (BASE_DIR / "static").exists() else []

MEDIA_URL = "/media/"
MEDIA_ROOT = Path(env("STORAGE_DIR"))

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Shared cache for login throttling and other short-lived application state.
REDIS_URL = env("REDIS_URL")
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

# Session Security
SESSION_COOKIE_AGE = env.int("SESSION_COOKIE_AGE", default=1800)  # 30 minutes
SESSION_EXPIRE_AT_BROWSER_CLOSE = env.bool("SESSION_EXPIRE_AT_BROWSER_CLOSE", default=True)
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True

# Celery Configuration (falls back to REDIS_URL when separate broker/backend vars are unset)
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="") or REDIS_URL
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="") or REDIS_URL
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)
CELERY_TASK_EAGER_PROPAGATES = env.bool("CELERY_TASK_EAGER_PROPAGATES", default=False)

# Protected System Secrets
SYSTEM_ADMIN_EMAIL = env("SYSTEM_ADMIN_EMAIL")
SYSTEM_ADMIN_INITIAL_PASSWORD = env("SYSTEM_ADMIN_INITIAL_PASSWORD")
SYSTEM_ADMIN_RECOVERY_EMAIL = env("SYSTEM_ADMIN_RECOVERY_EMAIL")
SYSTEM_ADMIN_RECOVERY_PHONE = env("SYSTEM_ADMIN_RECOVERY_PHONE")

# Storage Configuration
STORAGE_BACKEND = env("STORAGE_BACKEND")
STORAGE_DIR = MEDIA_ROOT

# Payment & SMS Provider Abstraction
PAYMENT_PROVIDER_BACKEND = env("PAYMENT_PROVIDER_BACKEND")
SMS_PROVIDER_BACKEND = env("SMS_PROVIDER_BACKEND")

# Outbound Email / SMTP Configuration (defaults overridden per environment)
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL = env.bool("EMAIL_USE_SSL", default=False)
EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=15)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="noreply@tcihlc.org")
ANYMAIL = {
    "BREVO_API_KEY": env("BREVO_API_KEY", default=""),
}

# Arkesel SMS Provider Configuration (used when SMS_PROVIDER_BACKEND=apps.notifications.providers.arkesel.ArkeselSmsProvider)
ARKESEL_API_KEY = env("ARKESEL_API_KEY", default="")
ARKESEL_SENDER_ID = env("ARKESEL_SENDER_ID", default="")
ARKESEL_API_URL = env("ARKESEL_API_URL", default="https://sms.arkesel.com/api/v2/sms/send")
ARKESEL_SANDBOX = env.bool("ARKESEL_SANDBOX", default=False)
ARKESEL_TIMEOUT_SECONDS = env.int("ARKESEL_TIMEOUT_SECONDS", default=15)
ARKESEL_WEBHOOK_SECRET = env("ARKESEL_WEBHOOK_SECRET", default="")
ARKESEL_CALLBACK_URL = env("ARKESEL_CALLBACK_URL", default="")

# Church Merchant Configuration
CHURCH_MERCHANT_NUMBERS = env("CHURCH_MERCHANT_NUMBERS")
PAYMENT_WEBHOOK_SECRET = env("PAYMENT_WEBHOOK_SECRET")
USSD_GATEWAY_SECRET = env("USSD_GATEWAY_SECRET")
USSD_SIMULATE_SUCCESS = env.bool("USSD_SIMULATE_SUCCESS", default=False)
RECEIPT_ACCESS_TOKEN_MAX_AGE = env.int("RECEIPT_ACCESS_TOKEN_MAX_AGE", default=86400)

# Proxy / Rate Limiting & Upload Guardrails
USE_X_FORWARDED_FOR = env.bool("USE_X_FORWARDED_FOR", default=False)
TRUSTED_PROXY_COUNT = env.int("TRUSTED_PROXY_COUNT", default=1)
EXCEL_MAX_UPLOAD_BYTES = env.int("EXCEL_MAX_UPLOAD_BYTES", default=5 * 1024 * 1024)
EXCEL_MAX_ROWS = env.int("EXCEL_MAX_ROWS", default=2000)
