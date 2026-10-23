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
    # Outbound SMS. Standalone: it refers to users only by the string in a FK,
    # so it can sit anywhere in this list.
    "apps.sms",
    "apps.teams",
    # After teams: billing hangs off a team and listens for new ones.
    "apps.billing",
    # After both: a client belongs to a team, and writing one is behind the
    # paywall.
    "apps.crm",
    # After crm: a cashbox quotes the same currencies a client is billed in,
    # and a banked payment points at the client-ledger row it came from.
    "apps.cashbox",
    # After crm: a product is priced in the same currencies a client is billed
    # in. Nothing else depends on it — the price list is read by quotes, never
    # the other way round.
    "apps.products",
    # Who a team buys from, and what it owes them. After cashbox: a payment to a
    # supplier can leave through a box, and the link is held on this side.
    "apps.suppliers",
    # Where goods sit and how many. After suppliers: a purchase line names the
    # payables row it arrived on, and the link is held on this side.
    "apps.warehouse",
    # What the team builds and sells. After warehouse and crm: a building names
    # its site warehouse, and a sale is paid through a client payment schedule.
    # The stock book's building tag points back here, so the two apps' first
    # migrations depend on each other in one direction each.
    "apps.estate",
    # Read-only reports across the books above. No models: every figure is
    # summed from the ledgers, schedules, sales and stock the other apps write.
    "apps.reports",
    # The vendor hub's licence for each team. After teams and billing: the
    # paywall asks it when BILLING_SOURCE is "hub".
    "apps.vendor",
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
        "CashboxKindEnum": "apps.cashbox.models.CashboxKindChoices.choices",
        "CashboxEntryKindEnum": "apps.cashbox.models.CashboxEntryKindChoices.choices",
        "ProductUnitEnum": "apps.products.models.ProductUnitChoices.choices",
        "SupplierEntryKindEnum": "apps.suppliers.models.SupplierEntryKindChoices.choices",
        "StockMovementKindEnum": "apps.warehouse.models.StockMovementKindChoices.choices",
        "BuildingStageEnum": "apps.estate.models.BuildingStageChoices.choices",
        "UnitKindEnum": "apps.estate.models.UnitKindChoices.choices",
        "UnitStatusEnum": "apps.estate.models.UnitStatusChoices.choices",
        "RoomKindEnum": "apps.estate.models.RoomKindChoices.choices",
        "SmsMessageStatusEnum": "apps.sms.models.SmsMessageStatus.choices",
        "SmsProviderStatusEnum": "apps.sms.models.SmsProviderStatus.choices",
        "PaymentReminderStatusEnum": "apps.crm.models.PaymentReminderStatus.choices",
        # Telegram's bot and message statuses are value-identical to the SMS
        # ones, so they reuse those names rather than duplicating them here.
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

# Outbound Telegram messages through a team's own bot. The worker
# (`manage.py tg_send`) drains the outbox; retries back off and then stop.
TELEGRAM_MAX_ATTEMPTS = env.int("TELEGRAM_MAX_ATTEMPTS", 5)
TELEGRAM_RETRY_BASE_SECONDS = env.int("TELEGRAM_RETRY_BASE_SECONDS", 60)
TELEGRAM_RETRY_MAX_SECONDS = env.int("TELEGRAM_RETRY_MAX_SECONDS", 3600)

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

# Payment reminders. Offsets are days relative to an instalment's due date —
# negative before it, 0 on the day, positive after. The worker
# (`manage.py crm_payment_reminders`) turns the offsets that fall today into SMS
# via each team's own provider, so a team with no provider is left alone.
# Emptying a list turns that side of the ladder off.
CRM_REMINDER_BEFORE_OFFSETS = env.list("CRM_REMINDER_BEFORE_OFFSETS", default=[7, 5, 3])
CRM_REMINDER_ON_DUE = env.bool("CRM_REMINDER_ON_DUE", default=True)
#: Fixed ladder: three nudges once the date is missed, then silence.
CRM_REMINDER_OVERDUE_OFFSETS = env.list("CRM_REMINDER_OVERDUE_OFFSETS", default=[1, 3, 7])

# The template each side of the ladder renders. Seeded by
# `manage.py crm_seed_reminder_templates` and editable in the admin afterwards.
CRM_REMINDER_TEMPLATES = {
    "before": env("CRM_REMINDER_TEMPLATE_BEFORE", default="payment_reminder"),
    "due": env("CRM_REMINDER_TEMPLATE_DUE", default="payment_due_today"),
    "overdue": env("CRM_REMINDER_TEMPLATE_OVERDUE", default="payment_overdue"),
}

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

# --- Vendor hub ------------------------------------------------------------

# Who the paywall asks. "local": the subscriptions above, as before. "hub": the
# signed licence the vendor hub delivers per team (apps/vendor). Run with
# "local" while the hub's licences arrive and the shadow log stays quiet, then
# flip. See apps/vendor/services.py.
BILLING_SOURCE = env("BILLING_SOURCE", default="local")
# Shared with the hub's Installation record; signs every hub -> product call.
# Empty means the vendor endpoints refuse everything.
VENDOR_SECRET = env("VENDOR_SECRET", default="")
# Base64 Ed25519 public key from the hub's `licence_keygen`. Public by design.
VENDOR_PUBLIC_KEY = env("VENDOR_PUBLIC_KEY", default="")
# How long a team the hub has not licensed yet may work, counted from creation.
VENDOR_TRIAL_DAYS = env.int("VENDOR_TRIAL_DAYS", 14)
# Shown to the hub as the deployed version (set to the git SHA at deploy).
APP_VERSION = env("APP_VERSION", default="")

# --- SMS -------------------------------------------------------------------

# Provider registry: code -> class. The code is also the URL segment of that
# gateway's delivery callback, /api/v1/sms/callbacks/<code>/, so adding one is a
# class plus a line here - no new route, no migration.
SMS_PROVIDERS = {
    "console": "apps.sms.providers.console.ConsoleProvider",
    "eskiz": "apps.sms.providers.eskiz.EskizProvider",
}
# "console" logs instead of sending. Development and tests default to it, so the
# whole pipeline runs without a credential or a per-message cost.
SMS_DEFAULT_PROVIDER = env("SMS_DEFAULT_PROVIDER", default="console")

# The worker drains up to this many messages per pass.
SMS_BATCH_SIZE = env.int("SMS_BATCH_SIZE", 12)  # Eskiz caps a batch call at 12
SMS_MAX_ATTEMPTS = env.int("SMS_MAX_ATTEMPTS", 5)
SMS_RETRY_BASE_SECONDS = env.int("SMS_RETRY_BASE_SECONDS", 60)
SMS_RETRY_MAX_SECONDS = env.int("SMS_RETRY_MAX_SECONDS", 3600)
SMS_HTTP_TIMEOUT = env.float("SMS_HTTP_TIMEOUT", 10.0)

# Passed to the gateway so it can report delivery back. Empty means no reports.
SMS_CALLBACK_URL = env("SMS_CALLBACK_URL", default="")
# When set, the callback route requires it as ?secret= or X-Sms-Secret.
SMS_CALLBACK_SECRET = env("SMS_CALLBACK_SECRET", default="")

# Encrypts per-team provider credentials at rest. Falls back to SECRET_KEY when
# unset. Rotating it makes stored credentials unreadable and they must be
# re-entered, so set it explicitly if SECRET_KEY is ever rotated on its own.
SMS_SECRET_KEY = env("SMS_SECRET_KEY", default="")

# Eskiz.uz credentials. Left empty, the provider refuses to send rather than
# failing halfway through a batch.
SMS_ESKIZ_BASE_URL = env("SMS_ESKIZ_BASE_URL", default="https://notify.eskiz.uz/api").rstrip("/")
SMS_ESKIZ_EMAIL = env("SMS_ESKIZ_EMAIL", default="")
SMS_ESKIZ_PASSWORD = env("SMS_ESKIZ_PASSWORD", default="")
SMS_ESKIZ_FROM = env("SMS_ESKIZ_FROM", default="")
# Currency the gateway bills in; cost reports are converted from its major units
# into minor units of this currency.
SMS_COST_CURRENCY = env("SMS_COST_CURRENCY", default="UZS")
# Eskiz documents no token lifetime, so this is a conservative cache window and
# a 401 always forces a fresh login regardless.
SMS_ESKIZ_TOKEN_TTL = env.int("SMS_ESKIZ_TOKEN_TTL", 60 * 60 * 24 * 29)
