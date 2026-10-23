# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Django 5 + DRF API for a construction-company SaaS sold to teams in Uzbekistan: phone-number login via the product's own Telegram bot, per-team CRM, client money ledger, team cashbox, SMS/Telegram messaging, billing with a paywall, and a staff-only operator console.

The web client is a separate repo — a Next.js app at `../../Bun/constructuzfront` (see `NEXT.md`, untracked working notes, for cross-repo backlog).

`README.md` is the long-form product and domain reference (56 KB, headings per subsystem). Read the relevant section before changing a subsystem's rules — it documents what is enforced and why.

## Commands

The Makefile calls `.venv/Scripts/python.exe` directly (Windows venv layout); on another platform call `python` yourself.

```bash
make install      # pip install -r requirements-dev.txt
make run          # manage.py runserver
make test         # pytest with coverage
make lint         # ruff check + black --check
make fmt          # ruff --fix + black
make ci           # ruff, black, makemigrations --check, spectacular, pytest -q — same order as CI
make schema       # dump schema.yml
make migrations / make migrate / make superuser / make shell
```

Running a subset:

```bash
pytest tests/test_cashbox.py
pytest tests/test_cashbox.py::test_name
pytest -k "reversal and not sms"
pytest -q --no-cov          # coverage is on by default via addopts
```

Tests default to in-memory SQLite. Postgres is the run that proves the partial unique indexes, check constraints and `select_for_update(skip_locked=True)` — SQLite agrees with all of it and enforces none:

```bash
TEST_DATABASE_URL=postgres://user:pass@127.0.0.1:5432/constructuz_test pytest -q
```

Cron-driven work is management commands, not a task queue: `tg_send`, `sms_send`, `sms_sync_status`, `crm_payment_reminders`, `crm_post_due`, `billing_sweep`. Local Telegram development uses `manage.py tg_poll` (delete the webhook first with `tg_webhook delete`) since there is no public HTTPS.

## Architecture

**Settings** split under `config/settings/`: `base.py` (everything), then `local`, `production`, `test`. Tests run `config.settings.test`, which pins its own `SECRET_KEY`, disables throttling, and leaves `BILLING_ENFORCED = False` — billing tests turn the paywall back on with `override_settings(BILLING_ENFORCED=True)`.

**Routing** is two files: `config/urls.py` (admin, schema, docs) and `config/api_urls.py`, everything under `/api/v1/`. Team-owned resources are nested under `teams/<uuid:team_pk>/…`; the team id in the path is what every queryset scopes to.

**Team scoping and permissions** are one mechanism, not per-app checks:

- `apps/teams/roles.py` is the single capability table. Capabilities are *derived* from the role (`leader` / `member`), never stored per member. Adding a permission is an entry here, not a migration.
- `apps/teams/viewsets.py::TeamScopedViewSet` resolves the team from the URL against the caller's memberships and runs object permissions on it, so capability checks and the paywall also cover `list` and `create`. A team the caller is not on is **404, not 403** — existence is not disclosed.
- `apps/teams/permissions.py::HasTeamCapability` reads `required_capability` (custom actions) or `capability_map` keyed by HTTP verb (plain verbs).
- `apps/vendor` holds the vendor hub's signed licence per team. `BILLING_SOURCE` (`local` | `hub`) decides whether `apps.billing.services.assert_team_active` / `assert_seat_available` / `entitlement` read local subscriptions or that licence; local billing is being retired in favour of the hub (README "The vendor hub").
- `apps/billing/permissions.py::HasActiveSubscription` is the paywall. It guards unsafe verbs only by default (`paywall_methods` widens or narrows it) and answers **402**, carrying the billing error's code — a lapsed team can still read its data and pay its invoice.

**Service layer.** Anything that writes a domain row goes through `apps/<app>/services.py` (or `crm/ledger.py`, `crm/reminders.py`, `telegram/outbox.py`), never through a serializer's `save()`. Views stay thin and the flows are testable without HTTP. Services raise their own error types (`CashboxError`, `CrmError`, `BillingError`, `TelegramOutboxError`) carrying a `code`; the views translate them.

**Errors** are uniform via `apps.core.exceptions.api_exception_handler`: `{"error": {"code", "message", "details"}}`, with per-field validation errors in `details`.

**Money is integer minor units.** `apps/billing/money.py` defines the `Money` value object used across billing, the ledger and the cashbox. Never floats, never a Decimal the driver may round. Amounts are parsed once from major units at the edge; DB columns are `BigIntegerField` + a 3-letter currency code. A cashbox holds exactly one currency — there is no exchange rate in this system, so nothing ever sums across currencies.

**The two books are append-only.** The client ledger (`apps/crm/ledger.py`) and the cashbox (`apps/cashbox/services.py`) share three rules:

1. A balance is `SUM(amount)` over the rows and nothing else — no cached total on a client, schedule or report.
2. The sign belongs to the entry *kind*, not the typist. Every service takes a positive amount; income vs expense decides direction.
3. Nothing is edited or deleted. A correction is `reverse_entry`, which posts the opposite and leaves both rows visible. Endpoints deliberately offer no PUT/PATCH/DELETE on entries.

Also: a payment schedule is a *promise*, not money. Nothing in a schedule reaches a balance until an instalment is posted, and the `posted_entry` OneToOne makes "posted exactly once" a database fact.

**Outbox pattern** for both SMS (`apps/sms`) and per-team Telegram bots (`apps/telegram/outbox.py`): request cycle enqueues a row, a cron command drains it claiming rows with `skip_locked` so several workers can share the queue. Bot tokens and provider credentials are encrypted at rest by the one scheme in `apps/sms/crypto.py` (keyed by `SMS_SECRET_KEY`), which the Telegram config reuses.

**Identity.** Custom user, `USERNAME_FIELD = "phone"` in E.164, UUID pk. Every phone number is normalised through `apps/core/phone.py` before storage or comparison (Telegram omits the leading `+` on some clients). There is no registration endpoint: accounts are created by the operator console (`apps/ops`) or held as a place by a team leader.

New domain models subclass `apps.core.models.BaseModel` (UUID pk + timestamps).

## Testing notes

- `conftest.py` provides `api_client`, `auth_client`, `user`, `telegram_user`, and `bot` (patches `get_bot` everywhere it is looked up, clearing its `lru_cache`). An autouse fixture clears the cache so DRF throttle history does not leak between tests and cause order-dependent 429s.
- `tests/test_query_counts.py` guards against N+1s by **comparing** a small page against a larger one rather than asserting a fixed query count — a hard number teaches the next person to bump the constant. Keep that shape when adding cases.
- CI (`.github/workflows/ci.yml`) runs lint, `makemigrations --check --dry-run`, `spectacular` schema build, and pytest on both SQLite and Postgres.

## Conventions

- ruff + black, line length 100, target py312. Formatting is enforced, not suggested.
- Model changes need their migration in the same change; CI fails on a missing one. Split a migration that mixes data changes and schema changes on the same table — Postgres refuses an `ALTER` with pending trigger events in the same transaction.
- Serializers must stay describable by drf-spectacular; the generated client is built from that schema.
- House comment style: docstrings and comments explain *why* a rule exists and what breaks without it, in prose, not what the next line does. Match it.
- Commit messages: `feat:` / `fix:` subject, then a body that argues the reasoning and names the trade-offs rejected.
