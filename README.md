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

## Billing and the paywall

The product is sold per team. A leader buys a **licence** for the team, which
covers `included_seats` people; everyone beyond that costs `seat_price` per
period. Seats are **prepaid quota** — adding a member with no seat free is
refused with `402`, not billed after the fact — which is what makes it settleable
through providers that only understand a single fixed-amount charge.

### How a purchase moves

```
subscribe / buy seats / renew   ->  Invoice (open)  +  Checkout
                                          |
                        gateway webhook (signed)  ->  Payment (paid)
                                          |
                                    apply_invoice()
                                          |
                        Subscription: status, seats, period_end
```

Nothing is granted when the buy endpoint returns. The invoice records *what
paying it will do* (`seats_delta`, `period_months`), and only a confirmed
payment applies it. That means the gate opens in exactly one place, and it
opens the same way whether a gateway confirmed the money or someone ticked
"mark as paid" in the admin.

`Invoice.applied_at` is the idempotency guard: a redelivered webhook, a double
callback and a hand-settled invoice all land in `apply_invoice`, and only the
first one moves anything.

### What is enforced

- **A team with no usable subscription cannot write anything.** Reads stay open,
  deliberately — a walled team must still be able to see its own invoice and pay
  it. (`HasActiveSubscription`, and `assert_team_active` underneath it.)
- **The seat quota is checked in the service layer**, not just the view, so every
  path onto a team goes through it.
- **A pending invite reserves a seat.** Otherwise a five-seat team could invite
  fifty numbers and have them all land the moment their owners signed in.
- **Underpayment never opens the gate.** A callback settling less than the
  invoice total is refused and recorded; there is no partly-paid invoice.
- **Webhooks fail closed.** Unsigned, missigned, stale (older than
  `BILLING_WEBHOOK_TOLERANCE`) or arriving with no `BILLING_WEBHOOK_SECRET`
  configured — all refused before the domain sees them.
- **Redelivery is a no-op.** `(gateway, event_id)` is unique; a repeat is
  answered from the stored event.
- **`BILLING_ENFORCED` fails closed.** With it on and no plans seeded, no team
  can do anything. Seeding the price list is a required step, not an optional
  one.
- **A refund does not claw seats back.** It is logged for a human, because
  dropping people off a team mid-shift is not a thing to do automatically.

### Setup

```bash
python manage.py migrate
python manage.py billing_seed_plans     # required: the wall fails closed
python -c "import secrets; print(secrets.token_urlsafe(32))"   # -> BILLING_WEBHOOK_SECRET
```

Then edit the prices in the admin. Run `python manage.py billing_sweep` from
cron (hourly or nightly) to keep stored statuses agreeing with the clock —
access is already correct without it, but reports and the admin are not.

### Adding a real gateway

One class and one line. `apps/billing/gateways/base.py` defines the whole
contract: turn an invoice into something payable, authenticate and normalise a
callback, and shape the acknowledgement that provider expects. Everything after
that — matching the invoice, recording the payment, granting seats — is
provider-independent.

```python
# apps/billing/gateways/payme.py
class PaymeGateway(BaseGateway):
    code = "payme"
    def create_checkout(self, invoice, *, return_url=""): ...
    def parse_event(self, request): ...        # raises WebhookAuthError
    def ack(self, event, outcome): ...         # JSON-RPC result envelope

# config/settings/base.py
BILLING_GATEWAYS = {
    "manual": "apps.billing.gateways.manual.ManualGateway",
    "payme": "apps.billing.gateways.payme.PaymeGateway",
}
```

The registry key is the webhook URL segment, so
`/api/v1/billing/webhooks/payme/` starts working with no new route and no
migration. The shipped `manual` gateway settles out of band (bank transfer, cash
office) through a signed callback, so the signature check, event storage,
idempotency and seat grant are all exercised from day one.

### Settling a manual payment

`billing_sign` builds the signed request with the same function the gateway
verifies with, so nobody has to sign by hand:

```bash
python manage.py billing_sign INV-202609-00001
# prints a ready-to-run curl; the signature covers the exact bytes
```

Or select the invoice in the admin and use **Mark as paid** — same code path,
same idempotency, recorded with an `admin:` reference so it is never later
mistaken for a gateway confirmation.

## The operator console

`apps/ops` is the staff-only side — the API the `/ops` screens in the frontend
are built on. It **sits alongside the Django admin**, not instead of it: daily
work lives here, while rare and destructive things (deleting rows, fixing data
by hand, granting permissions) stay in the admin, which does not depend on this
code being right.

`IsAdminUser` is declared on a base class rather than per view, so a new
endpoint added to that module is staff-only by default — forgetting to say so
cannot quietly expose every customer's billing. `is_staff` is now returned by
`/auth/me/` (read-only) so a client can decide whether to offer the console at
all; every endpoint re-checks it.

Two rules shape the numbers:

- **Currencies are never added together.** There is no exchange rate in this
  system, and inventing one would turn a reporting screen into a source of wrong
  figures. Every total is reported per currency.
- **Recurring revenue counts only what recurs.** A yearly licence is divided by
  twelve rather than landing in the month it was paid; a lifetime licence
  contributes nothing, or a one-off would overstate the business every month
  thereafter.

Reads are generous, writes are few: settle an invoice, void one, edit a price.
Settling goes through the same `mark_invoice_paid` a gateway callback does — the
same grant, the same locking, the same idempotency — and records who confirmed
it against which bank reference. Changing a price never touches an existing
subscription, so `code`, `currency` and `period` are read-only: an invoice was
priced against them, and changing one would silently restate history.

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
  teams/            # Team, Membership, Invite, capability table
  billing/          # Plan, Subscription, Invoice, Payment, gateways, paywall
tests/              # 196 tests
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
| GET | `/api/v1/billing/plans/` | Bearer | The price list |
| GET | `/api/v1/billing/teams/<id>/entitlement/` | member | May this team use the product? |
| GET/POST/DELETE | `/api/v1/billing/teams/<id>/subscription/` | leader | Read · buy a licence · cancel |
| POST | `/api/v1/billing/teams/<id>/subscription/seats/` | leader | Buy more seats |
| POST | `/api/v1/billing/teams/<id>/subscription/renew/` | leader | Invoice the next period |
| POST | `/api/v1/billing/teams/<id>/subscription/resume/` | leader | Undo a pending cancellation |
| GET | `/api/v1/billing/teams/<id>/invoices/` | leader | Invoices, newest first |
| POST | `/api/v1/billing/teams/<id>/invoices/<id>/checkout/` | leader | How to pay an open invoice |
| POST | `/api/v1/billing/webhooks/<gateway>/` | signature | Payment gateway callback |
| GET | `/api/v1/ops/overview/` · `/revenue/` | **staff** | MRR, owed, what needs chasing |
| GET | `/api/v1/ops/subscriptions/` | **staff** | Every tenant's licence |
| GET | `/api/v1/ops/invoices/` | **staff** | Every invoice |
| POST | `/api/v1/ops/invoices/<id>/settle/` · `/void/` | **staff** | Confirm a payment · write one off |
| GET/PATCH | `/api/v1/ops/plans/<code>/` | **staff** | The price list |
| GET | `/api/v1/ops/webhooks/` | **staff** | The callback log |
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
- **Seed the price list before going live.** `BILLING_ENFORCED` defaults to on
  and fails closed, so a deployment with no plans is a deployment where no team
  can do anything. `python manage.py billing_seed_plans`, then set the real
  prices in the admin.
- `BILLING_WEBHOOK_SECRET` is what stands between the internet and a free
  licence. Unset, the webhook refuses everything — which is correct, but means
  no payment can ever be confirmed. Rotating it invalidates any callback already
  in flight.
- Run `billing_sweep` from cron. Access is correct without it; the admin and any
  report are not.
- Money is stored as integer minor units everywhere (`apps/billing/money.py`).
  Nothing in the billing path touches a float.
- `ATOMIC_REQUESTS = True` wraps each request in a transaction.
- Prune spent sessions periodically, e.g.
  `PhoneLoginSession.objects.filter(expires_at__lt=now - timedelta(days=7)).delete()`.
