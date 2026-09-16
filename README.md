# constructuz — Django REST API template

Django 5 + DRF. **Phone-number login confirmed through your own Telegram bot.**
No SMS provider, no per-message cost — Telegram vouches for the number.

## Stack

| Concern | Choice |
| --- | --- |
| Framework | Django 5.x, Django REST Framework |
| Identity | Custom user, `USERNAME_FIELD = "phone"` (E.164), UUID pk |
| Login | Telegram bot: deep link + shared contact, or code by DM |
| Tokens | `djangorestframework-simplejwt`, rotation + blacklist |
| Docs | `drf-spectacular` (Swagger UI + ReDoc) |
| Config | `django-environ`, `.env`, split settings per environment |
| DB | SQLite by default, PostgreSQL via `DATABASE_URL` |
| Tests | pytest + pytest-django, 46 tests |
| Lint | ruff + black |

## How the login works

Two paths, chosen automatically by `POST /auth/phone/start/`.

### First login — `mode: "link"`

The number is unknown, so Telegram has to vouch for it.

```
client                      API                        Telegram
  │  POST /auth/phone/start │                              │
  │  {"phone": "+9989..."}  │                              │
  │ ───────────────────────►│  create PhoneLoginSession    │
  │ ◄─────────────────────── │  {session_id, deep_link, qr_svg}
  │                          │                              │
  │  user opens deep_link / scans QR                        │
  │ ───────────────────────────────────────────────────────►│
  │                          │  /start <nonce>   (webhook)  │
  │                          │◄──────────────────────────── │
  │                          │  "Share my phone number" ───►│
  │                          │                              │
  │  user taps the button                                   │
  │                          │  message.contact  (webhook)  │
  │                          │◄──────────────────────────── │
  │                          │  verify + create user        │
  │  POST /auth/phone/poll  │                              │
  │ ───────────────────────►│                              │
  │ ◄─────────────────────── │  {status, access, refresh, user}
```

The account is created on first confirmation — there is no separate register call.

### Returning login — `mode: "code"`

The phone is already bound to a `telegram_id`, so the bot DMs a six-digit code
and the client posts it to `POST /auth/phone/verify/`.

### Why the contact button, not the Login Widget

Telegram's Login Widget and Mini App `initData` authenticate a *Telegram
account* but never expose a phone number. `request_contact` is the only bot API
that returns a number Telegram itself has verified.

## What is enforced

These are the rules the handlers implement; each has a test.

- **A shared contact must be the sender's own.** Telegram lets anyone forward a
  third party's contact card, so `contact.user_id` is compared to the sender's
  `from.id`. Without this check anyone could sign in as any number they have
  saved. (`test_forwarded_third_party_contact_is_rejected`)
- **The verified number must match the one the session opened with.** A mismatch
  fails the session instead of logging the sender in under a different account.
- **Sessions are single-use.** Tokens are issued once, then the session moves to
  `consumed`; a replayed poll gets `410`.
- **Codes are hashed**, never stored in plaintext, and lock out after
  `PHONE_LOGIN_MAX_ATTEMPTS`.
- **Two rate limits:** a DRF scope (`phone_login`, 10/hour per IP) and a
  per-phone DB window (`PHONE_LOGIN_RATE_MAX` per `PHONE_LOGIN_RATE_WINDOW`).
- **Starting a new login invalidates the previous pending one** for that number.
- **The webhook fails closed.** It checks the URL secret *and* the
  `X-Telegram-Bot-Api-Secret-Token` header, and refuses everything if
  `TELEGRAM_WEBHOOK_SECRET` is unset. It always answers `200` on valid calls,
  because Telegram redelivers non-2xx updates indefinitely.

## Layout

```
config/
  settings/{base,local,production,test}.py
  urls.py           # admin, schema, docs
  api_urls.py       # everything under /api/v1/
apps/
  core/             # base models, pagination, error envelope, phone, QR, health
  users/            # User, PhoneLoginSession, services.py, auth endpoints
  telegram/         # bot client, update handlers, webhook, tg_* commands
tests/              # 46 tests
conftest.py         # api_client / user / telegram_user / bot fixtures
```

`apps/users/services.py` holds the login orchestration so the views stay thin
and the flow is testable without HTTP.

## Quickstart

```powershell
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt

copy .env.example .env      # then set SECRET_KEY + the TELEGRAM_* values
python manage.py migrate
python manage.py createsuperuser      # prompts for a phone number
python manage.py runserver
```

### Bot setup

1. Message [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token.
2. Put the token and the bot's `@username` in `.env`.
3. Generate a webhook secret:
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`
4. Point Telegram at your public HTTPS URL:

```bash
python manage.py tg_webhook set --base-url https://api.example.com
python manage.py tg_webhook info
python manage.py tg_webhook delete
```

**Local development** has no public HTTPS, so long-poll instead — the whole
login flow works against `runserver`:

```bash
python manage.py tg_webhook delete   # Telegram won't serve both at once
python manage.py tg_poll
```

## Endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/v1/auth/phone/start/` | – | Begin login → `mode: link` or `code` |
| POST | `/api/v1/auth/phone/poll/` | – | Poll a `link` session for tokens |
| POST | `/api/v1/auth/phone/verify/` | – | Submit the six-digit code |
| POST | `/api/v1/auth/login/` | – | Phone + password (accounts that set one) |
| POST | `/api/v1/auth/refresh/` | – | Rotate access token |
| POST | `/api/v1/auth/verify/` | – | Validate a token |
| POST | `/api/v1/auth/logout/` | Bearer | Blacklist refresh token |
| GET/PATCH | `/api/v1/auth/me/` | Bearer | Own profile |
| POST | `/api/v1/auth/password/set/` | Bearer | Set or change password |
| POST | `/api/v1/telegram/webhook/<secret>/` | secret | Telegram updates |
| GET | `/api/v1/health/` · `/ready/` | – | Liveness · readiness |
| GET | `/api/schema/` · `/api/docs/` · `/api/redoc/` | – | OpenAPI · Swagger · ReDoc |

### Example

```bash
# 1. start
curl -X POST localhost:8000/api/v1/auth/phone/start/ \
  -H "Content-Type: application/json" \
  -d '{"phone":"+998901234567"}'
# {"session_id":"...","mode":"link","deep_link":"https://t.me/yourbot?start=...","qr_svg":"data:image/svg+xml;base64,..."}

# 2. open deep_link in Telegram, tap "Share my phone number"

# 3. poll
curl -X POST localhost:8000/api/v1/auth/phone/poll/ \
  -H "Content-Type: application/json" \
  -d '{"session_id":"..."}'
# {"status":"confirmed","access":"...","refresh":"...","user":{...}}

curl localhost:8000/api/v1/auth/me/ -H "Authorization: Bearer <access>"
```

`qr_svg` is a ready-to-use `data:` URI — drop it straight into `<img src>` for
desktop users who need to scan with their phone.

Poll statuses: `pending` → `confirmed` (once, with tokens), or `expired` /
`failed`. Poll takes `session_id` in the **body**, not the path, to keep the
session identifier out of access logs and proxy history.

## Phone numbers

Everything is normalised to E.164 (`+998901234567`) by `apps/core/phone.py`
before it is stored or compared — Telegram omits the leading `+` on some
clients. Numbers typed without a country code are parsed against
`DEFAULT_PHONE_REGION` (default `UZ`).

## Error envelope

Every error response, via `apps.core.exceptions.api_exception_handler`:

```json
{"error": {"code": "invalid_code", "message": "Incorrect code.", "details": {}}}
```

Validation errors put the per-field errors in `details`.

## Adding an app

```bash
mkdir apps/orders
python manage.py startapp orders apps/orders
```

1. Set `name = "apps.orders"` and a `label` in `apps/orders/apps.py`.
2. Add `"apps.orders"` to `LOCAL_APPS` in `config/settings/base.py`.
3. Subclass `apps.core.models.BaseModel` (UUID pk + timestamps).
4. Add `path("orders/", include("apps.orders.urls"))` to `config/api_urls.py`.

## Commands

```bash
make test      # pytest with coverage
make lint      # ruff
make fmt       # ruff --fix + black
make schema    # dump schema.yml
```

Without make: `.venv/Scripts/python.exe -m pytest`, etc.

Tests never touch the network — the `bot` fixture patches the Telegram client
at all three import sites and asserts on what the bot was asked to send.

## Docker

```bash
docker compose up --build       # api on :8000, postgres on :5432
```

## Production notes

- `SECRET_KEY`, `ALLOWED_HOSTS`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`
  and `TELEGRAM_WEBHOOK_SECRET` have no defaults in
  `config/settings/production.py` — the process will not boot without them. A
  missing bot token would otherwise silently disable the only sign-in path.
- Keep `TELEGRAM_REQUIRE_SECRET_HEADER=True`; it is forced on in production.
- Rotating `TELEGRAM_WEBHOOK_SECRET` means re-running `tg_webhook set`.
- The DRF `phone_login` throttle uses the default local-memory cache, which is
  per-process. Point `CACHES` at Redis before running more than one worker, or
  the per-IP limit is multiplied by your worker count. The per-phone DB limit is
  unaffected.
- `ATOMIC_REQUESTS = True` wraps each request in a transaction.
- Prune spent sessions periodically, e.g.
  `PhoneLoginSession.objects.filter(expires_at__lt=now - timedelta(days=7)).delete()`.
