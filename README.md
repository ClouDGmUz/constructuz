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
| Tests | pytest + pytest-django, 583 tests |
| Lint | ruff + black |

## How somebody gets on the product

It is sold, not signed up for. There is no registration form and no endpoint
behind one: an account exists because the supplier created it, or because a
team leader held a place for that number.

```bash
# the supplier, from the operator console
POST /api/v1/ops/accounts/    {"phone": "90 555 00 11", "company_name": "Nurafshon Qurilish"}
# -> the account, the team, and that person leading it, in one transaction
```

Confirming a phone in Telegram proves who somebody is; it does not create
anything. An unknown number is refused **in the bot**, after the person has
already proved the number is theirs — refusing at the login form instead would
turn it into a way to ask "is this company one of yours?" one number at a time.

The one account created outside provisioning is an invited one: a leader has
already decided that person belongs on their crew, and making them wait for a
second person to act would strand somebody who was told to install the app.

A customer cannot create a team. `POST /api/v1/teams/` is not routed, and
`create_team` is called from the provisioning endpoint, where deciding who gets
to be on the product belongs.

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

## The vendor hub

Billing is moving out of this product into the vendor hub
(`ClouDGmUz/vendor-hub`, contract in its `docs/CONTRACT.md`). The hub owns
plans, prices, Payme and every team's balance; this product keeps only
`apps/vendor`, which stores the licence the hub signs for each team and lets
the paywall decide from it.

- `GET /api/v1/vendor/status` and `PUT /api/v1/vendor/licences/<team>` are for
  the hub only. Every call is HMAC-signed with `VENDOR_SECRET`; licences are
  Ed25519-signed and checked with `VENDOR_PUBLIC_KEY`, so a row edited in this
  database cannot open a team. An older serial is refused (409).
- `BILLING_SOURCE` picks who the paywall asks. `local` (default) is the
  in-product billing above, unchanged. While it is `local` and a public key is
  set, every paywall check also logs `vendor shadow: …` when the hub's licence
  would decide differently. Once that log stays quiet, set `hub`.
- Under `hub`: a team with no paid licence rides `VENDOR_TRIAL_DAYS` (14) from
  creation; after `valid_until` it keeps working for the licence's
  `grace_days`, then writes answer 402. The seat quota is the plan's
  `limits.seats` (no key = unlimited). `GET …/entitlement/` gains `source`
  and `account_id` (the `CON-0001` payment id to pay into).
- `/status` also reports each team's local subscription, so the hub can import
  existing customers before the switch.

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

## Clients

`apps/crm` is the customer list. A client belongs to exactly one team, and
every query in the module starts from the caller's own memberships, so another
company's client list is a 404 rather than a 403 — its existence is not
disclosed.

Three models, and the split between them is the whole design:

- **`Client`** — the fields every screen needs: name, phone, email, location
  (country, region, district, city, address, postal code, and optional
  coordinates), kind, status, source, owner, tax id, external reference.
- **`ClientContact`** — the people at that client. A company has a director who
  signs and a foreman who answers the phone; both are contacts, at most one is
  primary.
- **`ClientNote`** — the history: calls, meetings, site visits, messages,
  notes. Written and read, never edited. A log that can be rewritten is not a
  log. `occurred_at` is separate from `created_at`, because a call logged the
  next morning belongs on the day of the call.

### What is enforced

- **A phone belongs to one client per team.** `unique_client_phone_per_team` is
  a partial index, so blank numbers repeat freely and the same customer may
  appear on two different teams. The service checks first for a readable
  refusal and translates the constraint's verdict when two requests race.
- **An imported reference belongs to one client per team.**
  `unique_client_ref_per_team`, so re-running an import updates rather than
  duplicates.
- **At most one primary contact.** `one_primary_contact`; promoting a contact
  demotes the incumbent in the same transaction.
- **Deleting archives.** `DELETE` sets `archived_at`; the notes, the contacts
  and the history stay, and `POST .../restore/` brings the client back. An
  archived client keeps its phone number reserved, so re-entering that number
  is refused with a message that says where to look rather than quietly
  creating a second copy of a customer somebody archived last month.
- **Only a leader decides ownership.** A member may read, create and edit
  clients — a crew that cannot record who it is building for keeps the customer
  list in somebody's phone — but `client.assign` and `client.archive` are the
  leader's. Sending `owner_id` without the capability is a 403, not a silent
  drop.
- **Writes are behind the paywall, reads are not.** A lapsed team can still
  read, search, export and tidy the list it paid to build. Walling a
  customer's own data is how an export becomes impossible at exactly the moment
  it is wanted.

### Built to stay fast

- Every listing is `(team, …)`-indexed: `-created_at`, `name`, `status`,
  `owner` and `archived_at` each have a composite index behind them, so one
  tenant's page never scans the table.
- Counts are annotated and the primary contact is prefetched, so a page of
  clients costs the same number of queries whether it holds three rows or ten
  thousand — `test_the_list_costs_the_same_whatever_its_length` is the guard.
- Pagination is the project default (`?page`, `?page_size`, max 100), filtering
  is a `FilterSet`, and free text is `?search=` over name, phone, email,
  address and reference.

```bash
# every active client in Yunusobod that nobody owns yet
GET /api/v1/teams/<team>/clients/?status=active&district=Yunusobod&unassigned=true

# the archive
GET /api/v1/teams/<team>/clients/?archived=true

# what was said, newest first
GET /api/v1/teams/<team>/clients/<client>/notes/
```

### Spreadsheets

`GET .../clients/export/` writes the list as an `.xlsx` and takes the same
`?search=` and filters as the list, so a download is exactly the page the caller
was looking at. It is **streamed**: the workbook is built in openpyxl's
write-only mode and the queryset is iterated in chunks, so a team with a very
large list can download it without the server holding the file, or the table,
in memory. `GET .../clients/template/` returns the blank workbook — header row,
column order, a frozen header, an autofilter, dropdowns for the choice fields,
the values behind them on a `Lists` sheet, and every heading carrying a comment
that says whether it is required or optional — and `POST .../clients/import/`
(multipart `file`) reads it back. The template ships in **English and Uzbek**:
`?lang=uz` writes the headings, notes, dropdown labels and guide in Uzbek, and
import reads either language, because both sets of headings and both sets of
choice labels are aliases. Headers are matched loosely (case, spaces,
underscores and punctuation ignored, plus common aliases), so a sheet assembled
by hand also imports. A row naming an `External ref` already on the team is
**updated**; the rest are created, so a re-run corrects rather than duplicates,
and a reference repeated within one file updates the row just created. A bad row
is reported with its line number and the rest of the file still lands. Import is
a write and sits behind the paywall; export and the template are reads and do
not.

#### Previewing an import

Send `dry_run` (query string or form field) to walk the file and report what it
would do without committing anything:

```bash
curl -X POST "…/clients/import/?dry_run=1" -H "Authorization: Bearer …" \
  -F file=@clients.xlsx
# {"created": 12, "updated": 3, "skipped": 1, "errors": [...],
#  "preview": [{"row": 2, "action": "create", "name": "…", …}], "truncated": false}
```

The preview is not an approximation — it takes the same code path against the
same rules and the same snapshot of the team, then rolls the transaction back.
Re-sending the same file without `dry_run` is the commit.

## Client money: schedules and the ledger

Two things live in `apps/crm/ledger.py`, and the line between them is the whole
design.

**A schedule is a promise.** `PaymentSchedule` holds a date range and a
currency; `ScheduledPayment` puts one amount against one date inside it. That
is what the client agreed to, and it moves no money. Next March's instalment is
not a debt today, so nothing in a schedule reaches a balance until it is
posted.

**The ledger is what happened.** `LedgerEntry` is one append-only table, and a
balance is `SUM(amount)` over it, filtered to one currency. Nothing caches a
total — not the client, not the schedule, not a report — so there is nothing
that can drift out of step with the rows it claims to summarise.

```
schedule → instalments  ──post──▶  ledger: charge (+)
                                   ledger: payment (−)   ← money received
                                   ledger: credit / write-off (−)
                                   ledger: refund (+)
                                   ledger: reversal (±)  ← corrections
                                   ─────────────────────
                                   balance = SUM(amount), per currency
```

### What is enforced

- **The sign belongs to the kind, not the typist.** `ledger_sign_matches_kind`
  is a database check: a charge is positive, a payment is negative, and a
  payment that raises a balance is simply not storable. Callers always pass a
  positive amount; the service decides the direction.
- **Nothing is ever edited.** `LedgerEntry.save()` refuses the second write,
  there is no PUT, PATCH or DELETE on the ledger, and the admin registers it
  read-only. The one correction is `POST .../reverse/`, which posts the
  opposite entry and leaves both visible — the history shows the mistake *and*
  the fix. Reversing the charge an instalment produced releases that instalment
  so it can be corrected and posted again.
- **An instalment is posted at most once.** `posted_entry` is a OneToOne, so a
  cron run and an impatient operator pressing the button at the same moment
  produce one charge, not two. The service takes a row lock first; the
  constraint is the backstop.
- **One amount per date.** `one_installment_per_date`, so a second tap on "add"
  is the same row rather than a duplicate nobody notices until the totals are
  wrong. Dates outside the schedule's range are refused, and the range cannot
  later shrink past its own instalments.
- **UZS and USD are never added together.** There is no exchange rate in this
  system, and inventing one would turn a balance into a guess. Every figure is
  reported per currency — `Money` raises rather than add two of them — and the
  balance endpoint always returns a row for each, zero included, so a screen
  renders the same shape either way.
- **Amounts are integer minor units**, end to end, reusing `apps/billing/money.py`.
  15 000 000.00 so'm is `1500000000`. No float ever touches money.
- **Money is leader-only.** `ledger.view` and `ledger.manage` are not in the
  member's capability set: a foreman has no business knowing what a customer is
  paying, and no way to record that cash arrived. Granting an estimator
  `ledger.view` is one line in `apps/teams/roles.py`.

### Setting a range and picking dates

```bash
# 1. the range
POST /api/v1/teams/<team>/clients/<client>/schedules/
{"title": "Villa contract", "currency": "UZS",
 "starts_on": "2026-03-01", "ends_on": "2026-05-31"}

# 2a. pick your own dates and amounts
POST .../schedules/<id>/installments/
{"due_on": "2026-03-15", "amount": 1500000000}

# 2b. or spread a total across the range
POST .../schedules/<id>/generate/
{"total": 10000000, "cadence": "monthly"}
# → 3 333 333 + 3 333 333 + 3 333 334; the last instalment absorbs the
#   rounding, so the parts add back to exactly the total

# 3. money arrives
POST .../ledger/
{"kind": "payment", "amount": 1500000000, "currency": "UZS",
 "occurred_on": "2026-03-15", "method": "cash", "reference": "R-42",
 "installment_id": "<instalment>"}
# naming an instalment posts its charge first if it is still only a plan, so
# an early payment cannot leave the account in credit against a promise

# 4. where things stand
GET .../balance/     # per currency: balance, charged, paid, overdue, next due
GET .../statement/?currency=UZS   # every movement, with a running balance
GET .../schedules/<id>/progress/  # per date: allocated, remaining, state
```

Instalment states are derived, never stored: `planned`, `due`, `overdue`,
`settled`, `cancelled`. `manage.py crm_post_due` turns what is due into charges
and is safe to run as often as you like — a night it does not run leaves the
books correct, just short of the charges that were meant to be raised.

## Team money: the cashbox

Where the client ledger answers *what a customer owes us*, `apps/cashbox/`
answers *what we are holding*. They are different questions and deliberately
different tables — a client can owe 40 000 000 while the drawer is empty, and
no single number can honestly say both.

**A `Cashbox` is a place money sits.** The drawer in the site office, a bank
account, a card. Named, owned by one team, and denominated in one currency.
Several per team is the normal case.

**A `CashboxEntry` is one movement.** Append-only, in minor units, and the only
source of a balance — nothing caches a total, for the same reason nothing
caches a client's.

```
Cashbox "Main cash" (UZS)          Cashbox "Bank" (UZS)
  opening (+)  ← the float          income (+)
  income  (+)  ← money in           expense (−)
  expense (−)  ← money out          ───────────────
  reversal(±)  ← corrections        balance = SUM(amount)
  ────────────────────────
  balance = SUM(amount)            team holdings = per currency, never summed across
```

**The sign convention is the opposite of the client ledger's, and that is not
an accident.** Here positive means *we are holding more*; there positive means
*the client owes more*. One customer paying 5 000 000 lowers their ledger
balance and raises a cashbox balance by the same amount — two rows disagreeing
in sign because they record two different facts about one event.

### What is enforced

- **The sign belongs to the kind, not the typist.** `cashbox_sign_matches_kind`
  is a database check: income and an opening float are positive, an expense is
  negative, and an expense that raises a balance is simply not storable.
  Callers always pass a positive amount; the service decides the direction.
- **Nothing is ever edited.** `CashboxEntry.save()` refuses the second write,
  there is no PUT, PATCH or DELETE on an entry, and the admin registers it
  read-only. The one correction is `POST .../reverse/`, which posts the
  opposite and leaves both visible. A reversal carries the reason of the row
  it undoes, so the report cancels in the same bucket.
- **Every movement has a reason, and a reason knows which way money moves.**
  `CashboxReason` is a catalogue each team owns, seeded from `SEED_REASONS` by
  a `post_save` signal the moment the team is created, so one more reason is a
  row a leader adds rather than a deploy. `direction` is `in`, `out` or `both`:
  a salary is not a thing money arrives as, so the movement form offers the
  reasons that can apply instead of the whole list twice, and the service
  refuses a mismatch with `reason_direction`. The check is on what a person
  posts, not on every row — a reversal carries the original's reason against
  the opposite sign, which is how a mistake gets corrected. Money in or out
  cannot be stored without a reason; the opening float is posted under the
  system's own `opening` row, which no picker offers and no caller may name. A
  reason history uses is `PROTECT`ed, so there is no delete on the endpoint at
  all: retiring one (`is_active: false`) takes it out of the pickers and leaves
  every row that quotes it readable, the same shape as closing a box. The code
  is not editable either — rows quote it and the report groups by it, so
  changing it would move history into a bucket of a new name.
- **A payment reaches a box at most once.** `source_ledger_entry` is a
  OneToOne, so a retry and an impatient operator produce one row, not two.
- **One event, both books, or neither.** Passing `cashbox=` to
  `record_payment()` writes the ledger row and the cashbox row in one
  transaction; a box that refuses — wrong team, wrong currency, closed — takes
  the ledger row down with it. Reversing a banked payment reverses the cashbox
  entry too: unwinding one and not the other is how a drawer comes to hold
  money the ledger says was never received.
- **A box holds one currency**, on the box and never copied onto the row, so an
  entry cannot drift into a currency its box does not hold. Team holdings are
  reported per currency and never added across, exactly as balances are.
- **An opening balance is the first row or nothing.** A float typed in after
  the fact would restate a history that was already correct.
- **A box still holding money cannot be closed.** A non-zero balance nobody can
  post against is money the books can never explain. Closing is archival — the
  rows stay readable, the name is freed, and `POST .../reopen/` undoes it.
- **Cash is leader-only.** `cashbox.view` and `cashbox.manage` are not in the
  member's set, and for a sharper reason than the client ledger: this is the
  company's own money, and a foreman who can post an expense can empty a box on
  paper. A team that wants a bookkeeper who records but does not decide grants
  `cashbox.view` and nothing else, one line in `apps/teams/roles.py`.

### Opening a box and moving money

```bash
# 1. a place for the money
POST /api/v1/teams/<team>/cashboxes/
{"name": "Main cash", "kind": "cash", "currency": "UZS"}

# 2. what was already in the drawer (first row only)
POST .../cashboxes/<id>/entries/
{"kind": "opening", "amount": 500000000, "occurred_on": "2026-01-01"}

# 3. money out
POST .../cashboxes/<id>/entries/
{"kind": "expense", "amount": 80000000, "reason": "fuel",
 "counterparty": "Lukoil", "reference": "R-118"}

# 4. money in from a client, either way round:
#    a) in one call, when the cash is handed over as it is recorded
#       record_payment(client=..., amount=..., currency="UZS", cashbox=box)
#    b) or afterwards, when the bank statement finally shows it
POST .../cashboxes/<id>/entries/bank-payment/
{"ledger_entry_id": "<the crm payment row>"}

# 5. where things stand
GET .../cashboxes/summary/              # per currency, then per box
GET  .../cashboxes/reasons/?direction=out # this team's pickable reasons
POST .../cashboxes/reasons/             # add one
PATCH .../cashboxes/reasons/<id>/       # rename, redirect, reorder, retire
GET .../cashboxes/<id>/statement/?since=2026-03-01
GET .../cashboxes/report/?currency=UZS&since=2026-03-01
```

A statement page opens on the balance of the day before `since`, so March
starts where February ended rather than at zero. The reason report gives
`incoming` and `outgoing` side by side rather than netted: a reason that took
10 000 000 in and paid 10 000 000 out is not the same as one nothing happened
in, and a single zero would say it was.

## Products: the price list

`apps/products/` is what a team sells and for how much. A `Product` is one
priced line — a kilogram of cement, a square metre of machine-applied plaster,
a day of an excavator — with a unit, a price in minor units, and exactly one
currency. `ProductCategory` groups them, and like `CashboxReason` it is a
catalogue each team owns rather than a choices list, so a crew that starts
doing roofing adds a row instead of waiting for a deploy.

**A product is a price list entry, not stock and not money.** Nothing here says
how many bags are in the yard, and nothing here reaches a balance. Those are
the cashbox's and the ledger's questions, and both of those books are
append-only for a reason this module does not share: a price is *meant* to be
edited, because next month cement costs something else.

### What is enforced

- **A member reads the price list; only a leader sets it.** `product.view` is
  the one money figure a member is trusted with, and deliberately: a foreman
  who cannot see what a square metre of plaster costs will invent a number on
  site. Deciding what the company charges is `product.manage`, which stays with
  the leader like every other decision about money here.
- **A price is never negative.** `product_price_not_negative` is a database
  check; the service answers `negative_price`. Zero is legal — a line given
  away with a job, or one quoted on request. A discount is a line on a quote,
  not a product, and a negative row here would quietly subtract from every
  total built out of this list.
- **A price is an integer count of minor units**, like every other amount in
  the system, and a product carries one currency because a price *is* a
  currency: the same excavator at 1 200 000 UZS a day and at 95 USD a day is
  two rows, and there is no exchange rate here to turn one into the other.
- **Nothing is deleted.** `DELETE` archives, `POST .../restore/` brings a line
  back, and a category any product sits in cannot be removed at all
  (`PROTECT`) — retire it with `is_active: false` instead. A quote that quoted
  a row has to stay readable.
- **A code is stable.** It is derived from the name when a row is created and
  never editable afterwards: a report groups by it, and a code that moved would
  silently change what it counted. A name this team already uses is a `409`
  rather than a `cement_2` nobody can explain.
- **A category belongs to one team.** The id arrives from a client, so
  `foreign_category` refuses to file one team's line under another team's
  heading.

```
GET  .../products/?search=cement&category=<id>&currency=UZS&price_max=2000000
GET  .../products/?archived=true          # the other side of the archive line
GET  .../products/categories/             # a bare list, with a count per group
```

The list hides archived lines unless `archived=true` asks for them, and the
categories come back unpaginated: a picker on a product form should not have to
fetch page two to offer "Roofing".

## Suppliers

`apps/suppliers/` is who a team buys from: the builders' merchant, the concrete
plant, the man with the excavator. A `Supplier` is a name plus the ways to
reach it — contact person, phone, address, a free-text note.

**A supplier carries no amount itself.** What the team owes it lives in a book
of its own, `SupplierEntry`, below — there is no cached "owed" column on the
supplier. A purchase may list the goods it bought, each line naming a product
from the price list — see the warehouse, below.

### What is enforced

- **A member reads the list; only a leader changes it.** `supplier.view` is on
  the member's side because the foreman on site is the one who rings the
  merchant when the sand runs out. `supplier.manage` stays with the leader:
  choosing who the company buys from is a decision about its money.
- **A phone number is one supplier per team.** Normalised to E.164 like every
  other number here, and held by the partial unique index
  `unique_supplier_phone_per_team`, so `93 555 66 77` and `+998935556677` are
  the same supplier and the second is a `409 duplicate_phone`. A blank phone is
  allowed and never collides. A name is not unique — two merchants of one name
  in two districts are two suppliers.
- **Nothing is deleted.** `DELETE` archives and `POST .../restore/` brings one
  back. An archived supplier keeps its number, so restoring can never clash.
- **Reads survive a lapsed licence.** Adding or editing one is behind the
  paywall; reading and archiving are not.

```
GET  .../suppliers/?search=anvar           # name, contact, phone, address
GET  .../suppliers/?archived=true          # the other side of the archive line
```

### What the team owes: the payables book

`apps/suppliers/ledger.py` is the third append-only book, beside the client
ledger and the cashbox, and keeps their three rules without exception: a
balance is `SUM(amount)` over `SupplierEntry` for one supplier and one currency,
the sign belongs to the kind, and a correction is `reverse_entry`. **Positive
means the team owes the supplier** — the mirror of the client ledger.

| Kind | Sign | What it is |
|---|---|---|
| `purchase` | + | Bought on credit: materials delivered, work done, not yet paid |
| `payment` | − | Money paid to the supplier |
| `return` | − | Goods sent back; the debt falls and no money moves |
| `reversal` | opposite | Undoes one row; both stay visible |

- **Leader only.** `payable.view` and `payable.manage`, like the client ledger
  and the cashbox: it is the company's debt, and a member who could post a
  payment could clear one on paper. A member's supplier list carries
  `balances: null`; a leader's carries each non-zero currency per supplier,
  summed in the list query itself rather than once per row.
- **A payment may leave a cashbox, and then it is one event.** Naming
  `cashbox_id` posts an expense in that box in the same transaction, under a
  `cashbox_reason` from the team's own catalogue — so the report of where money
  went says "Materials", not "Supplier". A closed box, a different currency or
  a reason money cannot leave under refuses the whole payment. Only a payment
  can name a box: a purchase on credit and a return move no money.
- **Reversed together or not at all.** Reversing such a payment puts the money
  back in the box and links the two reversals the way the originals were
  linked. Reversing the cashbox row on its own is refused with
  `reverse_at_source`; the cashbox entry serializer says `is_supplier_payment`
  so a screen need not offer that button. A banked *client* payment has no such
  guard, because banking it was a separate act from receiving it.
- **Paying ahead is allowed.** A payment before any purchase leaves the balance
  negative — the supplier owes the team goods — which is the truth, not an
  error.
- **Reads survive a lapsed licence**; recording a movement does not.

```
POST .../suppliers/<id>/entries/            # {"kind": "purchase", "amount": 500000000, "currency": "UZS"}
POST .../suppliers/<id>/entries/            # {"kind": "payment", "amount": 200000000,
                                            #  "cashbox_id": "<box>", "cashbox_reason": "materials"}
POST .../suppliers/<id>/entries/<id>/reverse/
GET  .../suppliers/<id>/balance/            # one row per currency, zero included
GET  .../suppliers/<id>/statement/?currency=UZS   # oldest first, running balance
GET  .../suppliers/payables/                # the team's total owed, per currency
```

## Warehouses and stock

`apps/warehouse/` is where a team keeps what it bought and how much of it is
there. A `Warehouse` is a place — the main yard, a container on a building
site, a rented shed — and a team has as many as it has places. It holds no
count of its own.

`apps/warehouse/stock.py` is the **fourth append-only book**, `StockMovement`,
and keeps the other three's rules: stock on hand is `SUM(quantity)` for one
warehouse and one product, the sign belongs to the kind, and a correction is
`reverse_movement`. **Positive means more is on the shelf.**

| Kind | Sign | What it is |
|---|---|---|
| `purchase` | + | Goods on a supplier's invoice, posted by the supplier's book |
| `return` | − | Goods sent back to the supplier, posted by the supplier's book |
| `write_off` | − | Used on the job, broken, lost |
| `transfer_out` / `transfer_in` | − / + | One move between two warehouses, as two rows |
| `adjustment` | either | A stocktake: the difference between the book and the shelf |
| `reversal` | opposite | Undoes one row; both stay visible |

### What is enforced

- **Quantities are decimals, not money.** Three places (`2.5` m³ of concrete,
  `0.75` t of rebar), carried as strings over the API. What goods *cost* sits
  only on supplier rows, in minor units, because it is the supplier's invoice
  that has a price.
- **A warehouse never holds less than nothing.** Every row that takes goods
  away locks the warehouse and checks the count first: a write-off, a transfer
  or a return of more than is there is a `409 insufficient_stock`. So is
  reversing a purchase whose goods were already used — the debt for cement that
  is in a foundation is still owed.
- **Goods from a supplier are one event with the debt.** A purchase or return
  on `POST .../suppliers/<id>/entries/` may carry `lines` (product, quantity,
  unit price) and a `warehouse_id`. The amount owed is then the lines' total,
  each rounded half-up to a minor unit once; an `amount` sent beside them must
  agree (`amount_mismatch`). Debt and goods are written in one transaction and
  refused together. Reversing the invoice takes the goods back out; reversing
  one of its stock rows alone is `reverse_at_source`. Lines stay optional, so
  excavator hire is still a purchase with an amount and no shelf.
- **A transfer is undone whole.** Reversing either half reverses both, so goods
  never leave one yard and arrive nowhere.
- **A stocktake says what was counted,** not by how much the book is wrong:
  `adjust` posts the difference, and is how goods that predate the system get
  into it. A count that already matches is `nothing_to_adjust`.
- **Time is not stock.** A product sold by the hour, day, month or job is
  `not_stockable`. An archived product cannot be bought again, but what is on
  the shelf can still be written off or moved.
- **Only an empty warehouse is archived** (`warehouse_not_empty`), because an
  archived yard still holding cement is cement nobody can see. Names are
  unique per team, archived ones included.
- **A member reads the counts; only a leader moves goods.** `stock.view` is on
  the member's side — the foreman needs to know whether there is cement in the
  yard before sending a van. `stock.manage` stays with the leader. What goods
  cost is `payable.view`: a member's movements carry `unit_price`, `cost` and
  `currency` as null.
- **Reads survive a lapsed licence**; moving goods does not.

```
POST .../suppliers/<id>/entries/            # {"kind": "purchase", "warehouse_id": "<yard>",
                                            #  "lines": [{"product_id": "<cement>",
                                            #             "quantity": "40", "unit_price": 4500000}]}
GET  .../warehouses/stock/                  # every product, total and per warehouse
GET  .../warehouses/<id>/stock/             # what one warehouse holds
POST .../warehouses/<id>/write-off/         # {"product_id": "...", "quantity": "3", "note": "Foundation"}
POST .../warehouses/<id>/adjust/            # {"product_id": "...", "counted": "37"}
POST .../warehouses/transfer/               # {"source_id", "destination_id", "product_id", "quantity"}
GET  .../warehouses/movements/?warehouse=<id>&product=<id>
POST .../warehouses/movements/<id>/reverse/
```

## Buildings and sales

`apps/estate/` is what a team builds and who each home is sold to. A **site**
("Sector 1") holds **buildings**; a building holds **units** — flats, shops,
parking spaces — on its floors. A **layout** is a floor-plan type many homes
share ("2 rooms, 65 m²", with its rooms described), so a block of forty
identical flats is described once.

```
site ── building ── unit (floor, number, area, layout)
          │  └─ floor rates       └─ reservation → sale ──▶ crm PaymentSchedule
          └─ norms           layout ── rooms, norms
```

**A home's status is derived, never stored.** `withheld` beats `sold` (a live
contract) beats `reserved` (a hold whose `reserved_until` has not passed)
beats `open`. It is annotated in the same query as the listing, so filtering
`?status=open` costs nothing extra, and a hold that ran out yesterday frees the
flat this morning with no job having run.

**A sale is a contract plus an ordinary payment schedule.** Selling a home
snapshots its area and rate, takes off any discount, and writes the plan into
the client ledger: the down payment due on signing, then N monthly instalments
anchored to the signing day, the last one absorbing the rounding so the plan
adds back to exactly the price. From there the ledger's machinery does the
rest — `crm_post_due` raises the charges, payments and the cashbox record the
money, reminders go out — none of it knowing a flat is involved.

**Material norms are a plan; the stock book is what happened.** A norm says
how much of a stock product one home of a layout uses, or one building uses
whatever is inside it (foundation, roof). A write-off may name the building
the goods were used on (`building_id`), and a building's consumption is minus
the sum of its tagged rows — a reversed write-off gives the plan its goods back.

### What is enforced

- **One live contract per home, one open hold per home.** Selling and
  reserving lock the home first and name the problem; `one_active_sale_per_unit`
  and `one_open_reservation_per_unit` decide a race. Holding again for the same
  client moves the date; for anyone else it is `409 unit_unavailable`. A home
  held for a client is sold to that client through the hold.
- **A signed price does not move.** `area`, `price_per_m2` and `list_price` on
  a sale are what they were that day; raising the building's rate next month
  changes the chessboard, not anybody's contract. The rate a sale uses is the
  home's own, else its floor's, else the building's.
- **One currency per building,** fixed once anything in it was sold
  (`currency_locked`) — every rate and contract underneath was written in it.
- **Cancelling a sale cancels only the plan.** Unposted instalments are
  cancelled and the home goes back on the market; charges already raised and
  payments already taken stay on the client's ledger, where a refund or a
  credit is recorded by a person who decides the amount.
- **Nothing is deleted.** `DELETE` archives, and is refused while it would
  hide something live: a site with standing buildings (`site_not_empty`), a
  building with homes sold or held (`building_has_sales`), a home sold or held
  (`unit_not_open`). A building cannot shrink under its own top floor.
- **Floors run 1 … N, basements −1 … −5.** No floor 0; a door number is unique
  per building.
- **Only a write-off, or its reversal, names a building**
  (`stock_only_consumption_names_a_building`). A stocktake or a transfer is not
  consumption.
- **A member sees what is built, never who bought it.** `estate.view` is on the
  member's side — the foreman needs the layouts and the material plan.
  `estate.manage`, `sale.view` and `sale.manage` are the leader's: a member's
  chessboard shows a flat as sold, with the buyer left null, and the summary's
  money is empty for them.
- **Reads survive a lapsed licence**; selling and building do not.

```
POST .../estate/sites/                          # {"name": "Sector 1"}
POST .../estate/buildings/                      # {"site_id", "name": "Block A", "floors": 9,
                                                #  "price_per_m2": 800000000, "currency": "UZS"}
POST .../estate/layouts/                        # {"name": "2 rooms", "area": "65.00", "rooms_count": 2,
                                                #  "rooms": [{"name": "Kitchen", "kind": "kitchen", "area": "12"}]}
POST .../estate/buildings/<id>/generate-units/  # {"floor_from": 1, "floor_to": 9,
                                                #  "layout_ids": [A, B, B, A], "numbering": "by_floor"}
POST .../estate/buildings/<id>/floor-rates/     # {"floor": 9, "price_per_m2": 900000000}
GET  .../estate/buildings/<id>/chessboard/      # floors top-down, homes with status and price
POST .../estate/units/<id>/reserve/             # {"client_id", "reserved_until": "2026-10-15"}
POST .../estate/units/<id>/sell/                # {"client_id", "discount": 0, "down_payment": 1560000000,
                                                #  "months": 24, "number": "A-12"}
GET  .../estate/buildings/<id>/summary/         # homes by status; contracted, collected, overdue
POST .../estate/layouts/<id>/norms/             # {"product_id": "<cement>", "quantity": "150"}
POST .../warehouses/<id>/write-off/             # {..., "building_id": "<block>"}
GET  .../estate/buildings/<id>/materials/       # planned, used, in stock, to buy — per product
```

## Reports

`apps/reports/` answers the questions that cross clients, buildings and
suppliers — the ones no single screen answers. No models: every figure is
summed from the books the other apps write, per currency, never across.

| Report | Question | Capability |
|---|---|---|
| `receivables/` | Who owes, and how late: current, 1–30, 31–60, 61–90, 90+ days | `ledger.view` |
| `collections/` | Per month: what fell due, what came in, what is still to come | `ledger.view` |
| `sales/` | Homes sold per month (count, m², value, average per m²); unsold stock per building | `sale.view` |
| `payables/` | What is owed each supplier today; bought and paid in the window | `payable.view` |
| `procurement/` | Materials across unfinished buildings: planned, used, in stock, to buy | `estate.view` |

### What is enforced

- **Aging is first in, first out.** Each late, unsettled instalment goes in
  the bucket for its days late. A payment that named no instalment still pays
  the oldest debt, so when late instalments exceed what the client owes, the
  excess comes off the oldest buckets first; the buckets never add up to more
  than the debt.
- **A missed sweep does not shrink a debt.** An instalment already due but not
  yet posted by `crm_post_due` counts as owed.
- **Reversed rows count as nothing.** Collected, bought and paid are each net
  of their own reversals.
- **A cancelled sale is counted apart** from the month's sales, not netted.
- **Stock is counted once.** Procurement sums the plans of every live building
  not yet completed against the team's stock once, not once per building.
- **`?export=xlsx`** answers any report as a workbook: typed columns, money
  in major units beside its currency.
- **`since` / `until`** default to the last twelve months; a malformed date is
  a 400, never "no filter".

## Payment reminders

`apps/crm/reminders.py` texts a client before and after an instalment falls
due. It is a two-stage design: the trigger job only decides *who* to remind and
writes into the SMS outbox; `sms_send` does the sending. So the trigger pass is
pure database work and never waits on a gateway.

```
manage.py crm_payment_reminders   (daily)   decide, record, enqueue
        │
        ▼
   PaymentReminder  +  SmsMessage (queued)
        │
        ▼
manage.py sms_send   (every minute)   →  the team's own provider
```

The ladder is days relative to a due date, so one integer models every trigger:

- **before** `CRM_REMINDER_BEFORE_OFFSETS` (default `7, 5, 3`)
- **on the day** `CRM_REMINDER_ON_DUE` (default on)
- **overdue** `CRM_REMINDER_OVERDUE_OFFSETS` (default `1, 3, 7`, then silence)

```bash
python manage.py crm_seed_reminder_templates    # once: the three bodies
python manage.py crm_payment_reminders          # cron, daily
python manage.py crm_payment_reminders --dry-run
python manage.py crm_payment_reminders --date 2026-03-10
```

### Per-team settings

The deployment defaults above are what a team gets until it sets its own. A
leader tunes them from **Settings → Reminders** in the app — on/off, the
offsets on each side, and the three message bodies (a blank box falls back to
the global template). The same through the API, all leader-only (`sms.manage`):

| Method | Path | Purpose |
| --- | --- | --- |
| GET/PATCH | `/api/v1/teams/<id>/reminders/settings/` | The team's policy, or the defaults |
| GET | `/api/v1/teams/<id>/reminders/clients/<id>/` | Every reminder for one client |
| POST | `/api/v1/teams/<id>/reminders/installments/<id>/send/` | Text one instalment now |

A `ReminderSettings` row is created on first save; until then the global
defaults apply, so nothing changes for teams that never open the screen.

### What is enforced

- **Once per instalment per offset.** `PaymentReminder` is unique on
  `(installment, offset_days)`, and the queued message carries a matching
  idempotency key, so a re-run or two workers still send one message.
- **Only what is unpaid.** Allocations are read the same way the ledger reads
  them, so a partial payment is reminded about the remainder and a settled
  instalment is silent.
- **Only what can be sent.** An instalment is reminded only if its schedule and
  itself are live, the client is not archived and has a phone, and the team has
  an installed provider. Anything else is left alone.
- **A missing template skips, it does not crash.** The reminder row records the
  reason as `skipped` and is retried on a later run in the same window — add
  the template (or connect a provider) before the day is out and it still goes.
- **Templates are the three situations**, not one per offset:
  `payment_reminder`, `payment_due_today`, `payment_overdue`, seeded in Uzbek
  and editable in the SMS admin. Context: `{{ client_name }}`, `{{ amount }}`,
  `{{ due_date }}`, `{{ days_left }}`, `{{ days_overdue }}`. A team can override
  the wording per situation; a blank override uses the global body.
- **Manual sends are logged too.** A leader can text one instalment now from the
  client's money screen; it is recorded in the same log, marked `manual`, and
  is deliberately repeatable.

## SMS

`apps/sms` sends outbound text messages. It is **not** the login path — sign-in
still goes through Telegram, so there is still no per-login cost — it is a
general way to reach a phone number with a reusable body.

Four models, and the split is the whole design:

- **`SmsTemplate`** — a body with `{{ placeholders }}`, written in the admin.
- **`SmsProviderConfig`** — one team's connection to one gateway, credentials
  encrypted at rest.
- **`SmsMessage`** — the outbox. One row per message, drained by a worker.
- **`SmsEvent`** — every delivery callback, stored before it is acted on.

Nothing is sent while a request is open. `enqueue()` writes a row; the
`sms_send` command drains the queue. So a provider outage, a slow gateway or a
burst of messages is a queue-depth problem rather than a timeout on somebody's
page — and several workers can run at once, because rows are claimed under
`select_for_update(skip_locked=True)` and no lock is held across the network
call.

```
enqueue(template, phone, context)  ->  SmsMessage (queued)
                                             |
                              manage.py sms_send  ->  provider
                                             |
                                   delivery callback  ->  SmsEvent + delivered_at
```

### Connecting a provider (per team)

SMS is a **per-team** setting: each team connects its own account and its
messages are billed to it. A team leader does this from **Settings → SMS** in
the web app, or through the API:

```bash
GET  /api/v1/teams/<team>/sms/providers/               # catalogue + what is connected
POST /api/v1/teams/<team>/sms/providers/eskiz/install/ # {"credentials": {...}}
POST /api/v1/teams/<team>/sms/providers/eskiz/test/    # re-check without changing anything
PATCH/DELETE /api/v1/teams/<team>/sms/providers/eskiz/ # enable, default, or remove
```

The catalogue tells the client which fields a provider needs, so the settings
screen renders the install form from the API rather than hard-coding Eskiz —
adding a gateway needs no frontend change. Installing runs a live check (Eskiz's
balance endpoint proves the credentials) and records `connected` or
`needs attention` on the row. Credentials go in and never come back out: a read
returns the sender and the health, not the secrets. `enqueue(..., team=...)`
sends through that team's connection and fails closed if it has none.

### Setting up a template and sending it

1. In the admin, add an **SMS template**: a `code` (e.g. `payment_due`), a body
   like `Hello {{ name }}, {{ amount }} is due.`, and the variable names it
   uses. The declared variables must match the placeholders in the body — a
   mismatch is refused, so a body can never fail at send time for a missing
   value.
2. Queue a message from anywhere in the code:

```python
from apps.sms.services import enqueue, send_template

send_template("payment_due", "+998901234567", {"name": "Aziz", "amount": "1 000 000"})
# or, without a template:
enqueue(phone="+998901234567", body="One-off message")
```

3. Run the worker from cron (every minute or few):

```bash
python manage.py sms_send              # one pass
python manage.py sms_send --watch      # keep running
python manage.py sms_send --dry-run    # how many are due
python manage.py sms_sync_status       # fill delivered/parts/cost (cron, minutes)
```

`enqueue` takes an `idempotency_key`: the same key returns the row it created
the first time rather than sending a second SMS, so a retried request is safe.

### The log

`GET /teams/<id>/sms/summary/` is a small report for a date range — counts,
delivery rate, cost, and a breakdown by template — and
`GET /teams/<id>/sms/messages/` is the log itself, filtered by `status`,
`template`, `provider`, `phone`, `from` and `to`, and paged. The same filters on
`.../messages/export/` stream it as a CSV. All leader-only, all read from the
database: opening the page never calls a gateway.

`status_detail` is where delivery and cost come from. A send only returns
`waiting`; `sms_sync_status` polls the gateway's status endpoint for recent
messages and fills `provider_status`, `parts_count`, `cost` and `delivered_at`.
Run it from cron alongside `sms_send` — without it, "delivered" and "cost" are
only as complete as the callbacks.

### What is enforced

- **The body is snapshotted at enqueue time.** Editing a template later never
  restates a message already queued or sent.
- **Templates are a whitelist of placeholders**, not Django templates: a body
  cannot grow loops or attribute lookups just because the engine understands
  them.
- **Retries back off, then stop.** A provider failure requeues the row with
  exponential backoff up to `SMS_MAX_ATTEMPTS`, then marks it `failed`.
- **A rejection is terminal.** A refusal (bad number, unapproved sender) is not
  retried, because it would fail identically.
- **Redelivered callbacks are a no-op.** `(provider, event_id)` is unique.
- **Credentials are encrypted at rest and never returned.** They are Fernet
  tokens keyed on `SMS_SECRET_KEY`; the API exposes only the sender and health.
- **A team without a provider fails closed.** `enqueue(team=...)` raises rather
  than quietly sending through the deployment's own account.
- **Only the leader can change it.** `sms.manage` is not in a member's
  capability set, and the API re-checks it on every call.

### Providers

`settings.SMS_PROVIDERS` maps a code to a class; the code is also the URL
segment of that provider's callback, `/api/v1/sms/callbacks/<code>/`.

- **`console`** logs instead of sending. It is the default in development and
  tests, so the whole pipeline runs without a credential or a cost.
- **`eskiz`** is the Eskiz.uz gateway (`notify.eskiz.uz`), with the token
  cached in-process and re-fetched on any 401. It sends in batches of up to
  twelve.

Adding another gateway is one class in `apps/sms/providers/` implementing
`send`, `send_batch` and the `fields` a team must fill in, plus one line in
`SMS_PROVIDERS` — no new route, no migration, and no frontend change. The
delivery callback is where a provider's own report format is normalised into a
status on the message.

The `SMS_ESKIZ_*` environment credentials are only the **deployment-wide
fallback** — a message queued with no team (ops, tests) uses them. Customer
messages use the team's own connection instead.

### Setup

```bash
python manage.py migrate
# then, in .env:
#   SMS_CALLBACK_URL=https://<your-api>/api/v1/sms/callbacks/eskiz/
#   SMS_CALLBACK_SECRET=<generate one>
#   SMS_SECRET_KEY=<generate one; encrypts stored credentials>
```

Each team then connects its own account under **Settings → SMS**. Point the
gateway's callback (Eskiz takes `callback_url` per send; the console provider
ignores it) at the callback route, and set `SMS_CALLBACK_SECRET` to require
`?secret=` on it.

## Telegram bots

The bot that signs people in is one thing; `apps/telegram` also lets a **team
connect its own bot** and message through it. It is the SMS outbox shape applied
to Telegram: a config, an outbox, a worker and a log.

```
manage.py tg_send   (cron, every minute)
  TelegramMessage (queued)  →  the team's bot  →  sendMessage
```

- **`TelegramBotConfig`** — one per team: a token (Fernet-encrypted, never
  returned), the `@username` read from `getMe`, and health. Installing a token
  calls `getMe`, so a wrong token is recorded as `needs attention` rather than
  saved blind. The capability is `sms.manage`, the same leader-only one the SMS
  side uses.
- **`TelegramMessage`** — the outbox. A recipient is either a team member
  (resolved to their linked `telegram_id`) or a raw chat id, which is how a
  client will be addressed once a flow exists to capture it. Bodies and labels
  are snapshots.
- **`manage.py tg_send`** — claims due rows under `skip_locked`, sends with the
  team's token, and backs off then stops on failure. `--dry-run`, `--watch`.

```bash
python manage.py tg_send                 # drain the outbox (cron)
python manage.py tg_send --dry-run
```

The API is team-scoped and leader-only — `GET/PATCH .../telegram/settings/`,
`POST .../telegram/install/`, `POST .../telegram/test/`,
`DELETE .../telegram/`, `POST .../telegram/send/`, and the log at
`.../telegram/messages/` (plus `/summary/` and `/messages/export/`). The app's
page is **Settings → Telegram**.

Note: a bot can only message someone who has started it. Team members already
have (they signed in through Telegram); clients do not yet, so the client half
is modelled but not reachable until a capture flow is added.

## Layout

```
config/
  settings/{base,local,production,test}.py
  urls.py           # admin, schema, docs
  api_urls.py       # everything under /api/v1/
apps/
  core/             # base models, pagination, error envelope, phone, QR, health
  users/            # User, PhoneLoginSession, services.py, auth endpoints
  telegram/         # sign-in webhook + per-team bots: config, outbox, tg_send
  sms/              # outbound SMS: templates, outbox, providers, delivery log
  teams/            # Team, Membership, Invite, capability table
  billing/          # Plan, Subscription, Invoice, Payment, gateways, paywall
  crm/              # Client, contacts, notes; schedules + the money ledger
                    #   me_views.py: the dashboard's cross-team reads
  cashbox/          # the team's own cash: boxes, movements in and out
  products/         # the price list: what the team sells and for how much
  suppliers/        # who the team buys from, and the payables book
  warehouse/        # where goods sit: warehouses and the stock book
  estate/           # sites, buildings, homes, layouts; reservations, sales, norms
  reports/          # receivables, collections, sales, payables, procurement
  ops/              # the staff-only operator console
tests/              # 851 tests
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
| POST | `/api/v1/sms/callbacks/<provider>/` | secret* | SMS delivery report (*only when `SMS_CALLBACK_SECRET` is set) |
| GET | `/api/v1/teams/<id>/sms/messages/` | leader | The SMS log, filtered and paged |
| GET | `/api/v1/teams/<id>/sms/messages/export/` | leader | The filtered log as CSV |
| GET | `/api/v1/teams/<id>/sms/summary/` | leader | Counts, delivery rate and cost |
| GET/POST/DELETE | `/api/v1/teams/<id>/telegram/` · /settings/ · /install/ · /test/ | leader | The team's bot |
| POST | `/api/v1/teams/<id>/telegram/send/` | leader | Queue a Telegram message |
| GET | `/api/v1/teams/<id>/telegram/messages/` · `/summary/` · `/messages/export/` | leader | The Telegram log |
| GET/PATCH | `/api/v1/teams/<id>/reminders/settings/` | leader | Reminder policy · set it |
| GET | `/api/v1/teams/<id>/reminders/clients/<id>/` | leader | Every reminder for one client |
| POST | `/api/v1/teams/<id>/reminders/installments/<id>/send/` | leader | Text one instalment now |
| POST | `/api/v1/ops/accounts/` | **staff** | Provision a customer: account + team + leader |
| GET | `/api/v1/me/clients/` | Bearer | Clients across every team you are on |
| GET | `/api/v1/me/calendar/` | Bearer | Agreed payment dates in a window |
| GET | `/api/v1/billing/plans/` | Bearer | The price list |
| GET | `/api/v1/billing/teams/<id>/entitlement/` | member | May this team use the product? |
| GET/POST/DELETE | `/api/v1/billing/teams/<id>/subscription/` | leader | Read · buy a licence · cancel |
| POST | `/api/v1/billing/teams/<id>/subscription/seats/` | leader | Buy more seats |
| POST | `/api/v1/billing/teams/<id>/subscription/renew/` | leader | Invoice the next period |
| POST | `/api/v1/billing/teams/<id>/subscription/resume/` | leader | Undo a pending cancellation |
| GET | `/api/v1/billing/teams/<id>/invoices/` | leader | Invoices, newest first |
| POST | `/api/v1/billing/teams/<id>/invoices/<id>/checkout/` | leader | How to pay an open invoice |
| POST | `/api/v1/billing/webhooks/<gateway>/` | signature | Payment gateway callback |
| GET/POST | `/api/v1/teams/<id>/clients/` | member | The client list · add a client |
| GET | `/api/v1/teams/<id>/clients/export/` | member | The list as an `.xlsx`, filters included |
| GET | `/api/v1/teams/<id>/clients/template/` | member | A blank import workbook |
| POST | `/api/v1/teams/<id>/clients/import/` | member | Create/update clients from `.xlsx` · `?dry_run` to preview |
| GET/PATCH/DELETE | `/api/v1/teams/<id>/clients/<id>/` | member | Read · edit · archive |
| POST | `/api/v1/teams/<id>/clients/<id>/restore/` | leader | Bring an archived client back |
| POST | `/api/v1/teams/<id>/clients/<id>/assign/` | leader | Hand the relationship to a member |
| GET/POST | `/api/v1/teams/<id>/clients/<id>/contacts/` | member | People at that client |
| POST | `/api/v1/teams/<id>/clients/<id>/contacts/<id>/primary/` | member | Promote a contact |
| GET/POST | `/api/v1/teams/<id>/clients/<id>/notes/` | member | The history · log a call or visit |
| GET/POST | `/api/v1/teams/<id>/clients/<id>/schedules/` | ledger | Payment plans · set a date range |
| PATCH/DELETE | `/api/v1/teams/<id>/clients/<id>/schedules/<id>/` | ledger | Retitle or move · cancel the plan |
| POST | `/api/v1/teams/<id>/clients/<id>/schedules/<id>/generate/` | ledger | Spread a total across the range |
| GET | `/api/v1/teams/<id>/clients/<id>/schedules/<id>/progress/` | ledger | Per date: paid, remaining, state |
| GET/POST | `.../schedules/<id>/installments/` | ledger | The dates · add one |
| PATCH/DELETE | `.../schedules/<id>/installments/<id>/` | ledger | Move or reprice · cancel |
| POST | `.../schedules/<id>/installments/<id>/post/` | ledger | Post it to the ledger as a charge |
| GET/POST | `/api/v1/teams/<id>/clients/<id>/ledger/` | ledger | Every movement · record one |
| POST | `/api/v1/teams/<id>/clients/<id>/ledger/<id>/reverse/` | ledger | Correct a row by posting its opposite |
| GET | `/api/v1/teams/<id>/clients/<id>/balance/` | ledger | Per currency: owed, paid, overdue, next due |
| GET | `/api/v1/teams/<id>/clients/<id>/statement/` | ledger | One currency, with a running balance |
| GET/POST | `/api/v1/teams/<id>/cashboxes/` | cashbox | The team's boxes · open one |
| GET/PATCH/DELETE | `/api/v1/teams/<id>/cashboxes/<id>/` | cashbox | Read · rename · close (empty boxes only) |
| POST | `/api/v1/teams/<id>/cashboxes/<id>/reopen/` | cashbox | Put a closed box back in use |
| GET/POST | `/api/v1/teams/<id>/cashboxes/<id>/entries/` | cashbox | Every movement · record one in or out |
| POST | `.../cashboxes/<id>/entries/bank-payment/` | cashbox | Put a client payment already on the ledger into the box |
| POST | `.../cashboxes/<id>/entries/<id>/reverse/` | cashbox | Correct a row by posting its opposite |
| GET | `/api/v1/teams/<id>/cashboxes/<id>/statement/` | cashbox | One box, with a running balance |
| GET | `/api/v1/teams/<id>/cashboxes/summary/` | cashbox | Holdings per currency, then per box |
| GET | `/api/v1/teams/<id>/cashboxes/reasons/` | cashbox | This team's pickable reasons, optionally `?direction=in\|out` or `?include_retired=1` |
| POST | `/api/v1/teams/<id>/cashboxes/reasons/` | cashbox | Add a reason; the code comes from the name |
| PATCH | `/api/v1/teams/<id>/cashboxes/reasons/<id>/` | cashbox | Rename, redirect, reorder or retire one |
| GET | `/api/v1/teams/<id>/cashboxes/report/` | cashbox | What the money went on, by reason, in one currency |
| GET/POST | `/api/v1/teams/<id>/products/` | member/leader | The price list · add a line |
| GET/PATCH/DELETE | `/api/v1/teams/<id>/products/<id>/` | member/leader | Read · reprice or rename · archive |
| POST | `/api/v1/teams/<id>/products/<id>/restore/` | leader | Bring an archived line back |
| GET/POST | `/api/v1/teams/<id>/products/categories/` | member/leader | This team's groupings · add one |
| PATCH | `/api/v1/teams/<id>/products/categories/<id>/` | leader | Rename, reorder or retire one |
| GET/POST | `/api/v1/teams/<id>/warehouses/` | member/leader | The team's warehouses · add one |
| GET/PATCH/DELETE | `/api/v1/teams/<id>/warehouses/<id>/` | member/leader | Read · rename · archive (empty only) |
| POST | `/api/v1/teams/<id>/warehouses/<id>/restore/` | leader | Bring an archived warehouse back |
| GET | `/api/v1/teams/<id>/warehouses/stock/` | member | Every product held, total and per warehouse |
| GET | `/api/v1/teams/<id>/warehouses/<id>/stock/` | member | What one warehouse holds |
| POST | `/api/v1/teams/<id>/warehouses/<id>/write-off/` | leader | Goods used, broken or lost |
| POST | `/api/v1/teams/<id>/warehouses/<id>/adjust/` | leader | A stocktake: post the difference |
| POST | `/api/v1/teams/<id>/warehouses/transfer/` | leader | Move goods between two warehouses |
| GET | `/api/v1/teams/<id>/warehouses/movements/` | member | The stock book; costs for the leader only |
| POST | `/api/v1/teams/<id>/warehouses/movements/<id>/reverse/` | leader | Correct a row by posting its opposite |
| GET/POST | `/api/v1/teams/<id>/estate/sites/` | member/leader | Sites · add one |
| GET/POST | `/api/v1/teams/<id>/estate/buildings/` | member/leader | Buildings · add one |
| POST | `/api/v1/teams/<id>/estate/buildings/<id>/generate-units/` | leader | Lay out a block's homes in one call |
| GET | `/api/v1/teams/<id>/estate/buildings/<id>/chessboard/` | member | The sales grid; buyers for the leader only |
| GET | `/api/v1/teams/<id>/estate/buildings/<id>/summary/` | member | Homes by status; money for the leader only |
| GET | `/api/v1/teams/<id>/estate/buildings/<id>/materials/` | member | Material plan against what was used |
| GET/POST | `/api/v1/teams/<id>/estate/layouts/` | member/leader | Floor-plan types, rooms, norms |
| GET/POST | `/api/v1/teams/<id>/estate/units/` | member/leader | Homes with derived status and price |
| POST | `/api/v1/teams/<id>/estate/units/<id>/reserve/` | leader | Hold a home for a client |
| POST | `/api/v1/teams/<id>/estate/units/<id>/sell/` | leader | Contract + payment schedule in the ledger |
| GET | `/api/v1/teams/<id>/estate/sales/` | leader | Contracts · `POST .../<id>/cancel/` |
| GET | `/api/v1/ops/overview/` · `/revenue/` | **staff** | MRR, owed, what needs chasing |
| GET | `/api/v1/ops/subscriptions/` | **staff** | Every tenant's licence |
| GET | `/api/v1/ops/invoices/` | **staff** | Every invoice |
| POST | `/api/v1/ops/invoices/<id>/settle/` · `/void/` | **staff** | Confirm a payment · write one off |
| GET/PATCH | `/api/v1/ops/plans/<code>/` | **staff** | The price list |
| GET/POST | `/api/v1/ops/users/` | **staff** | Every account · add one by hand |
| GET/PATCH | `/api/v1/ops/users/<id>/` | **staff** | One account · correct or switch it off |
| POST | `/api/v1/ops/users/<id>/teams/` | **staff** | Put an account on a team · or start one it leads |
| DELETE | `/api/v1/ops/users/<id>/teams/<id>/` | **staff** | Take an account off a team |
| GET | `/api/v1/ops/teams/` | **staff** | Every team, licensed or not |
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
make lint      # ruff + black --check
make fmt       # ruff --fix + black
make ci        # everything CI runs, in the same order
make schema    # dump schema.yml

python manage.py crm_post_due               # post instalments that have come due (cron)
python manage.py crm_payment_reminders      # queue today's payment reminders (cron)
python manage.py sms_send                   # drain the SMS outbox (cron)
python manage.py sms_sync_status            # refresh delivery status and cost (cron)
python manage.py tg_send                    # drain the Telegram outbox (cron)
```

Without make: `.venv/Scripts/python.exe -m pytest`, etc.

`tests/test_query_counts.py` guards a different property from the rest of the
suite: that a list endpoint costs the same number of queries for ten rows as it
does for one. The assertion is a comparison rather than a hard number, because
`assertNumQueries(7)` breaks on every honest refactor and teaches the next
person to bump the constant without reading why it moved. It found two N+1s the
day it was written — `is_reversed` on both the ledger and the cashbox walks a
reverse OneToOne, and neither list was joining it.

Every pull request runs the same five checks on GitHub Actions
(`.github/workflows/ci.yml`): ruff, `black --check`, `makemigrations --check`,
the OpenAPI schema, and the suite — the last on **both** SQLite and Postgres.
Both, because a laptop runs one and production runs the other, and the
guarantees that matter here are only as good as the engine enforcing them: the
partial unique indexes, the check constraints holding both sign conventions,
and the `skip_locked` the outbox workers share a queue with. SQLite will agree
with all of it and prove none of it. Set `TEST_DATABASE_URL` to run the
Postgres pass locally.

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
- SMS is optional: `SMS_DEFAULT_PROVIDER` defaults to `console`, which only
  logs. Teams connect their own accounts under Settings → SMS; those
  credentials are encrypted with `SMS_SECRET_KEY` (falling back to
  `SECRET_KEY`), so set it explicitly if `SECRET_KEY` is ever rotated. Run
  `sms_send` from cron and set `SMS_CALLBACK_SECRET` for authenticated delivery
  reports. Setting the deployment-wide provider to `eskiz` still requires the
  `SMS_ESKIZ_*` fallback credentials at boot.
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
