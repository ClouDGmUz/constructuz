"""Base settings shared by every environment."""

from datetime import timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    SECRET_KEY=(str, ""),
    ALLOWED_HOSTS=(list, ["*"]),
    CORS_ALLOWED_ORIGINS=(list, []),
    DATABASE_URL=(str, f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
    TIME_ZONE=(str, "UTC"),
    DEFAULT_PHONE_REGION=(str, "UZ"),
    TELEGRAM_BOT_TOKEN=(str, ""),
    TELEGRAM_BOT_USERNAME=(str, ""),
    TELEGRAM_WEBHOOK_SECRET=(str, ""),
    TELEGRAM_WEBHOOK_BASE_URL=(str, ""),
)

environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("SECRET_KEY")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")

DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "django_filters",
    "corsheaders",
    "drf_spectacular",
]

LOCAL_APPS = [
    "apps.core",
    "apps.users",
    # Applications from numbers the bot has refused. Depends on the login
    # session, so it comes after users.
    "apps.onboarding",
    "apps.telegram",
    "apps.teams",
    # After teams: billing hangs off a team and listens for new ones.
    "apps.billing",
    # After both: a client belongs to a team, and writing one is behind the
    # paywall.
    "apps.crm",
    # The staff-only operator console. Reads across every tenant, so it comes
    # last and depends on the others rather than the other way round.
    "apps.ops",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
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
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {"default": env.db("DATABASE_URL")}

_db = DATABASES["default"]
_db["ATOMIC_REQUESTS"] = True

# Django reads these from the per-database dict. A module-level CONN_MAX_AGE is
# silently ignored, so setting it there would leave connections unpooled.
_db["CONN_MAX_AGE"] = env.int("CONN_MAX_AGE", 60)
_db["CONN_HEALTH_CHECKS"] = env.bool("CONN_HEALTH_CHECKS", True)

if _db["ENGINE"].endswith("postgresql"):
    _options = _db.setdefault("OPTIONS", {})
    # Managed Postgres (Neon, RDS, Supabase) refuses plaintext connections.
    # `?sslmode=` in DATABASE_URL wins; this is only the fallback.
    _options.setdefault("sslmode", env("PGSSLMODE", default="require"))
    _options.setdefault("connect_timeout", env.int("PG_CONNECT_TIMEOUT", 10))

    # Neon's "-pooler" host is PgBouncer in transaction mode: a connection is
    # handed back to the pool between statements, so a named server-side cursor
    # cannot survive to be fetched from. Django uses those for .iterator().
    if "-pooler" in (_db.get("HOST") or ""):
        _db["DISABLE_SERVER_SIDE_CURSORS"] = True

AUTH_USER_MODEL = "users.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Django REST Framework -------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.DefaultPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": (
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "anon": "60/min",
        "user": "1000/hour",
        "phone_login": "10/hour",
        "access_request": "20/hour",
    },
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=env.int("ACCESS_TOKEN_MINUTES", 15)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=env.int("REFRESH_TOKEN_DAYS", 7)),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": env("API_TITLE", default="Constructuz API"),
    "DESCRIPTION": env("API_DESCRIPTION", default="Django REST API"),
    "VERSION": env("API_VERSION", default="0.1.0"),
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": "/api/v1",
    # Two different "role" choice sets exist: the full set on Membership and
    # Invite, and the member-only set the write endpoints accept (leadership
    # moves through the transfer endpoint, never a role field). Naming the full
    # one keeps the generated client enums stable.
    # The operator console serializes the same choice sets as the tenant API
    # does, so every one of them now appears in more than one component. Without
    # a name here, drf-spectacular falls back to a hashed name like
    # `Status267Enum`, which changes whenever the components do and churns every
    # generated client.
    "ENUM_NAME_OVERRIDES": {
        "TeamRoleEnum": "apps.teams.roles.Role.choices",
        "AssignableTeamRoleEnum": "apps.teams.roles.ASSIGNABLE_ROLES",
        "InviteStatusEnum": "apps.teams.models.InviteStatus.choices",
        "SubscriptionStatusEnum": "apps.billing.models.SubscriptionStatus.choices",
        "InvoiceStatusEnum": "apps.billing.models.InvoiceStatus.choices",
        "InvoiceKindEnum": "apps.billing.models.InvoiceKind.choices",
        "InvoiceLineKindEnum": "apps.billing.models.InvoiceLineKind.choices",
        "PaymentStatusEnum": "apps.billing.models.PaymentStatus.choices",
        "WebhookEventStatusEnum": "apps.billing.models.WebhookEventStatus.choices",
        "BillingPeriodEnum": "apps.billing.models.BillingPeriod.choices",
        "ClientKindEnum": "apps.crm.models.ClientKindChoices.choices",
        "ClientStatusEnum": "apps.crm.models.ClientStatusChoices.choices",
        "ClientSourceEnum": "apps.crm.models.ClientSourceChoices.choices",
        "ClientNoteKindEnum": "apps.crm.models.NoteKindChoices.choices",
        "ClientCurrencyEnum": "apps.crm.models.CurrencyChoices.choices",
        "LedgerEntryKindEnum": "apps.crm.models.LedgerEntryKindChoices.choices",
        "PaymentMethodEnum": "apps.crm.models.PaymentMethodChoices.choices",
    },
}

CORS_ALLOWED_ORIGINS = env("CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = True

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {name} {process:d} {thread:d} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "verbose"},
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
    "loggers": {
        "django.db.backends": {"level": "WARNING", "propagate": False, "handlers": ["console"]},
        # httpx logs every request URL at INFO, and the Telegram API embeds the
        # bot token in the path (api.telegram.org/bot<TOKEN>/method). At INFO
        # that writes the token into stdout, log files and any log shipper.
        "httpx": {"level": "WARNING", "propagate": False, "handlers": ["console"]},
        "httpcore": {"level": "WARNING", "propagate": False, "handlers": ["console"]},
    },
}

# --- Telegram phone login --------------------------------------------------

DEFAULT_PHONE_REGION = env("DEFAULT_PHONE_REGION")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_BOT_USERNAME = env("TELEGRAM_BOT_USERNAME").lstrip("@")
TELEGRAM_WEBHOOK_SECRET = env("TELEGRAM_WEBHOOK_SECRET")
TELEGRAM_WEBHOOK_BASE_URL = env("TELEGRAM_WEBHOOK_BASE_URL")

# Telegram echoes the registered secret in X-Telegram-Bot-Api-Secret-Token.
# Keep this on in production; turn it off only to replay captured updates.
TELEGRAM_REQUIRE_SECRET_HEADER = env.bool("TELEGRAM_REQUIRE_SECRET_HEADER", True)

# Deep-link sessions stay open long enough to install/open Telegram.
PHONE_LOGIN_LINK_TTL = env.int("PHONE_LOGIN_LINK_TTL", 600)  # seconds
PHONE_LOGIN_CODE_TTL = env.int("PHONE_LOGIN_CODE_TTL", 300)  # seconds
PHONE_LOGIN_MAX_ATTEMPTS = env.int("PHONE_LOGIN_MAX_ATTEMPTS", 5)
PHONE_LOGIN_RATE_WINDOW = env.int("PHONE_LOGIN_RATE_WINDOW", 3600)  # seconds
PHONE_LOGIN_RATE_MAX = env.int("PHONE_LOGIN_RATE_MAX", 5)  # sessions per phone per window

# --- CRM -------------------------------------------------------------------

# ISO-3166 alpha-2 code new clients are created in. Blank leaves the field
# empty and the client picks.
DEFAULT_COUNTRY = env("DEFAULT_COUNTRY", default="UZ")

# --- Billing ---------------------------------------------------------------

# The paywall. On by default, and it fails closed: a deployment with no plans
# seeded has no teams that can do anything. That is the safe direction for a
# paywall, but it does make `manage.py billing_seed_plans` a required step
# after migrating. Turn it off to run the product without billing at all.
BILLING_ENFORCED = env.bool("BILLING_ENFORCED", True)

# How long a lapsed subscription keeps working while a late payment clears. A
# bank transfer that arrives a day after the period ended should not lock a
# crew out on site.
BILLING_GRACE_DAYS = env.int("BILLING_GRACE_DAYS", 3)
BILLING_INVOICE_DUE_DAYS = env.int("BILLING_INVOICE_DUE_DAYS", 7)

# Gateway registry: URL segment -> class. The webhook route is
# /api/v1/billing/webhooks/<segment>/, so adding a provider is one class in
# apps/billing/gateways/ plus one line here - no new route, no migration.
BILLING_GATEWAYS = {
    "manual": "apps.billing.gateways.manual.ManualGateway",
}
BILLING_DEFAULT_GATEWAY = env("BILLING_DEFAULT_GATEWAY", default="manual")

# Shared secret for the manual gateway's webhook. Left empty, that endpoint
# refuses every callback - the correct behaviour for an unconfigured money
# endpoint.
BILLING_WEBHOOK_SECRET = env("BILLING_WEBHOOK_SECRET", default="")
BILLING_WEBHOOK_TOLERANCE = env.int("BILLING_WEBHOOK_TOLERANCE", 300)  # seconds

# Shown to the customer by the manual gateway in place of a payment page.
BILLING_MANUAL_PAYEE = env("BILLING_MANUAL_PAYEE", default="")
BILLING_MANUAL_INSTRUCTIONS = env(
    "BILLING_MANUAL_INSTRUCTIONS",
    default=(
        "Transfer the amount shown and quote the invoice number as the payment "
        "reference. Access opens once the payment is confirmed."
    ),
)
