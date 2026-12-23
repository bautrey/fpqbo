# Fortium Partners QuickBooks Online Integration

**Project:** fpqbo - QuickBooks Online API Integration & Testing
**Status:** Production (deployed on Render)

## Architecture

The `fortium-qbo/` directory contains a FastAPI service deployed at **https://qbo-oauth.onrender.com** that:
- Manages OAuth2 tokens for multiple QBO companies in a Render PostgreSQL database (the `fpqbo` database on the shared `fortium-render-production-postgres` cluster, instance `dpg-d5dcfmqli9vc73dfrfvg-a`, Oregon). Migrated off Supabase on 2026-05-22.
- Auto-refreshes tokens via a background scheduler (every 45 minutes)
- Exposes a REST API for QBO data access (invoices, accounts, vendors, etc.)
- Provides an admin UI for managing connected companies (Google OAuth login)

### Connected Companies
| Code | Company | Region |
|------|---------|--------|
| FOR-138 | Fortium Partners, LP. | US |
| FOR-971 | Fortium Partners Canada LP | CA |
| FOR-336 | Fortium Partners GP, LLC | US |
| AUT-691 | Autrey Investments LLC | US |

### IMPORTANT: Token Management
- **DO NOT** use the root `.env` file for QBO access — those credentials are from a deprecated Intuit app
- Tokens are managed automatically by the deployed service's background scheduler
- Admin UI: https://qbo-oauth.onrender.com (requires @fortiumpartners.com Google login)

### API Keys (macOS Keychain)
All `/api/*` endpoints require an `X-API-Key` header. Keys are stored in macOS Keychain:

```bash
# US company (FOR-138), read/write, for local scripts and sessions on this Mac
security find-generic-password -a "burkestudio" -s "fpqbo-api-key-us" -w

# Canada company (FOR-971)
security find-generic-password -a "burkestudio" -s "fpqbo-api-key-ca" -w

# Fortium Partners GP, LLC (FOR-336)
security find-generic-password -a "burkestudio" -s "fpqbo-api-key-for336" -w

# Autrey Investments LLC (AUT-691)
security find-generic-password -a "burkestudio" -s "fpqbo-api-key-aut691" -w

# Sandbox BUR-015 (company_id 5), read/write, for testing write operations
security find-generic-password -a "burkestudio" -s "fpqbo-api-key-sandbox" -w
```

Each deployed caller has its own key, so a leak can be revoked without taking the others down. The shared US "Pipeline" key leaked and was revoked on 2026-10-09.

| Caller | Where it reads the key | Keychain copy | Access |
|--------|------------------------|---------------|--------|
| pipeline (Render `srv-d5dcep1r0fns73agnu20`) | env `FPQBO_API_KEY` | `fpqbo-api-key-pipeline` | read-only |
| fortiumtax-api (Render `srv-d7ru8hflk1mc73ddeep0`) | env `FPQBO_API_KEY` | `fpqbo-api-key-fortiumtax` | read/write |
| FortiumHermes (AWS) | SSM `/fortiumhermes/extractors/fpqbo-api-key` | `fpqbo-api-key-hermes` | read-only |
| PartnerConnect read-only (`fqbo_1e8047b`) | was AWS Secrets Manager `partner-connect-uat` / `partner-connect-prod`, key `fpqbo-api-key` | `fpqbo-api-key-partnerconnect` | REVOKED 2026-12-10; PartnerConnect uses the two write keys below |
| PartnerConnect US write (FOR-138) | PartnerConnect's own secret | `fpqbo-api-key-partnerconnect-us` | read/write |
| PartnerConnect CA write (FOR-971) | PartnerConnect's own secret | `fpqbo-api-key-partnerconnect-ca` | read/write |
| Talent (FOR-138; talent-api, Render `srv-d5t8cfq4d50c73bvt960`) | env on talent-api | `fpqbo-api-key-talent` | read/write |
| payouts | its own "Payouts" / "Payouts - Canada" keys | — | read/write |

Each key covers exactly one company: a request whose `company_id` differs from the key's company gets 403.

Before revoking a key, look for its callers in Render env vars, AWS SSM, AWS Secrets Manager, n8n credentials and `~/projects`, not only on this machine. PartnerConnect was missed on 2026-10-09 because nobody searched Secrets Manager.

**Usage:**
```bash
API_KEY=$(security find-generic-password -a "burkestudio" -s "fpqbo-api-key-us" -w)
curl -s -H "X-API-Key: $API_KEY" "https://qbo-oauth.onrender.com/api/invoices/"
curl -s -H "X-API-Key: $API_KEY" "https://qbo-oauth.onrender.com/api/accounts/"
```

To create new API keys, use the admin UI or `POST /admin/api-keys/` (requires admin session).

## API Endpoints

All `/api/*` endpoints require `X-API-Key` header.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/companies/` | List companies for API key |
| GET | `/api/invoices/` | List invoices |
| GET | `/api/invoices/by-doc-number/{doc_number}` | Get invoice by doc number |
| GET | `/api/customers/` | List customers |
| GET | `/api/vendors/` | List vendors |
| GET | `/api/accounts/` | Chart of accounts |
| GET | `/api/bills/` | List bills |
| GET | `/api/payments/` | List payments |
| GET | `/api/bill-payments/` | List bill payments |
| GET | `/api/credit-memos/` | List credit memos |
| GET | `/api/deposits/` | List deposits |
| GET | `/api/estimates/` | List estimates |
| GET | `/api/journal-entries/` | List journal entries |
| GET | `/api/purchases/` | List purchases |
| GET | `/api/purchase-orders/` | List purchase orders |
| GET | `/api/refund-receipts/` | List refund receipts |
| GET | `/api/sales-receipts/` | List sales receipts |
| GET | `/api/transfers/` | List transfers |
| GET | `/api/vendor-credits/` | List vendor credits; `doc_number` filters to an exact DocNumber (blank is 400) |
| GET | `/api/items/` | List items |
| GET | `/api/employees/` | List employees |
| GET | `/api/departments/` | List departments |
| GET | `/api/time-activities/` | List time activities |
| GET | `/api/company/info` | Company info |
| GET | `/api/company/preferences` | Company preferences |
| GET | `/api/tax/agencies` | List tax agencies |
| GET | `/api/tax/codes` | List tax codes |
| GET | `/api/tax/rates` | List tax rates |
| GET | `/api/reference/currencies` | List company currencies |
| GET | `/api/reference/exchange-rates` | List exchange rates |
| GET | `/api/reference/payment-methods` | List payment methods |
| GET | `/api/reference/terms` | List terms |
| GET | `/api/reference/classes` | List tracking classes |
| GET | `/api/reference/customer-types` | List customer types |
| GET | `/api/attachments/` | List attachments |
| GET | `/api/recurring-transactions/` | List recurring transactions |
| GET | `/api/changes` | Records QuickBooks changed or deleted since `since` (required), one `{entity, id, deleted, record}` row each; optional `entities=Invoice,Bill`; next `since` is the `X-Changes-Watermark` header, valid only for the entities that call asked for (split calls each keep their own checkpoint) |
| GET | `/api/reports/trial-balance` | Trial Balance report |
| GET | `/api/reports/balance-sheet` | Balance Sheet report |
| GET | `/api/reports/profit-and-loss` | P&L report |
| GET | `/api/reports/general-ledger` | General Ledger report |
| POST | `/api/customers/` | Create a customer (a `ParentRef` makes a sub-customer, sent with `Job: true`) |
| PATCH | `/api/customers/{id}` | Sparse-update a customer's names, contact, addresses, terms, notes or `Active`; `CurrencyRef` refused |
| GET | `/api/vendors/lookup` | Find vendors, active and inactive, by exact `display_name` and/or `email` (one required; 503 if the walk is truncated) |
| GET | `/api/accounts/lookup` | Find accounts, active and inactive, by exact `name`; returns every match, so read `FullyQualifiedName` / `ParentRef` |
| POST | `/api/vendors/` | Create a vendor (accepts `Request-Id`; `Vendor1099` is passed through, and omitted means the SDK default `false`) |
| PATCH | `/api/vendors/{id}` | Sparse-update a vendor; only `{"Vendor1099": true\|false}` is accepted, anything else is 400 (no write if already set; 409 on a SyncToken conflict, 404 when missing) |
| POST | `/api/vendors/{id}/activate` | Set a vendor active (no write if already; 409 on a SyncToken conflict, 503 when QBO throttles, 400 when QBO refuses) |
| POST | `/api/vendors/{id}/deactivate` | Set a vendor inactive (no write if already; 409 / 400 as above) |
| POST | `/api/accounts/` | Create an account (chart of accounts) (accepts `Request-Id`) |
| POST | `/api/accounts/{id}/activate` | Set an account active (no write if already; 409 / 400 as above) |
| POST | `/api/accounts/{id}/deactivate` | Set an account inactive (no write if already; 409 / 400 as above) |
| POST | `/api/items/` | Create an item (product/service) |
| POST | `/api/reference/classes` | Create a tracking class; tag lines with it via `ClassRef` (bills, journal entries, vendor credits) |
| POST | `/api/bills/` | Create a bill |
| POST | `/api/bills/{bill_id}` | Update a bill (sparse update) |
| POST | `/api/bill-payments/` | Create a bill payment (also applies VendorCredit via `LinkedTxn`) |
| POST | `/api/bill-payments/{id}/void` | Void a bill payment (idempotent; returns `already_voided` if it was) |
| POST | `/api/payments/` | Record a client payment against invoices (`Line[].LinkedTxn`); deposit account must be Bank or Other Current Asset |
| POST | `/api/payments/{id}/void` | Void a client payment, reopening its invoices (idempotent; returns `already_voided`) |
| POST | `/api/vendor-credits/` | Create a vendor credit (accepts `Request-Id`) |
| POST | `/api/journal-entries/` | Create a journal entry |
| POST | `/api/journal-entries/{id}/void` | Always 400: QuickBooks cannot void a journal entry; delete it (#133) |
| DELETE | `/api/journal-entries/{id}` | Delete a journal entry |
| DELETE | `/api/bills/{bill_id}` | Delete a bill |
| DELETE | `/api/invoices/{invoice_id}` | Delete an invoice |
| POST | `/api/invoices/` | Create an invoice (closed field list; only given fields are sent; `Request-Id` honored) |
| PATCH | `/api/invoices/{id}` | Set `EmailStatus` (`NotSet`/`NeedToSend`/`EmailSent`); no-op if already set |
| GET | `/api/invoices/{id}/pdf` | Invoice PDF (`application/pdf`) |
| POST | `/api/invoices/{id}/void` | Void an invoice (idempotent; returns `already_voided`) |

**`Request-Id`:** the vendor, account and vendor-credit creates take an optional `Request-Id` header (1 to 50 characters of `A-Za-z0-9_-`, else 400 before any QBO call). It goes to QBO as `requestid`, and a repeat of the same id returns the original result instead of creating a second record. Use a fresh id per operation. The activate/deactivate routes don't take one: QBO would replay an earlier answer, and they're already idempotent.

**Write-route error codes:** when QBO refuses a write that goes through `run_qbo_write` (every create, vendor/account activate and deactivate, payment and bill-payment void, bill, invoice, journal-entry and vendor-credit delete), the route answers 400 with `detail` = `QBO refused: <QBO's own text>`. A stale SyncToken (5010) is 409, a throttle (3001) is 503. Auth, severe, unsupported and not-found faults stay 500 `QBO API error: ...`. Bill update has its own handler with the same codes, plus 409 for 5310. Every delete and void re-reads the record and answers from what QuickBooks holds: 200 only when it is gone or voided, 503 when it is unchanged or cannot be read (re-read before retrying), 404 when it did not exist. The journal entry void is the exception: always 400. After a 500 on a bill update, re-read before retrying. On a create, a 400 without the `QBO refused:` prefix means the payload failed before anything was sent. Once `save()` starts, anything other than a Fault QBO returned answers 500 `QBO API error: The <entity> create may have reached QuickBooks, ... Re-read before retrying.` That includes the SDK's code-10000 HTTP or JSON errors. Never retry a create on that 500 without re-reading first, or pass a Request-Id where the route takes one (#89).

**`active_only=false`** returns inactive rows too (it sends `Active IN (true, false)`; before 2026-11-24 it sent no Active filter and QBO hid inactive rows).

**Incremental sync (#33):** every paged list endpoint takes `changed_since`, an ISO 8601 instant with an explicit offset (`2026-09-18T14:32:07Z`), and returns only records whose `MetaData.LastUpdatedTime` is at or after it. A value without an offset is a 422. It is separate from `start_date`/`end_date`, which filter `TxnDate`. Under `changed_since` the Active-filtered lists include inactive rows unless `active_only=true` is sent. Deletions never appear on a list endpoint; `GET /api/changes` reports them, for the last 30 days and only for the entity types it accepts (TimeActivity, tax, attachments, currencies and customer types have no deletion feed); a `since` within an hour of 30 days ago or older is a 422, because QuickBooks would silently answer with only the last 30. A mirror that far behind needs a full rebuild from the list endpoints; the procedure is #110. Its watermark is taken 120 seconds before the request started, so rows edited near it come back on the next call: upsert by entity and id, never append. The routes that cannot filter (`/api/recurring-transactions/`, `/api/reference/exchange-rates`, `/api/bill-payments/by-bill/{id}`, the two lookups, `/api/changes`) answer `changed_since` with a 422.

All list endpoints also have `GET /{id}` variants for fetching by ID (except exchange rates, company info, and preferences).

## Account Structure (Fortium Partners US)

### Capital Accounts
- **311000** - Partner Contributions - Class A (equity parent, Id 82)
- **311xxx** - Individual partner capital accounts (children of 311000)
- **311500** - Partner Distributions (separate equity account, no sub-accounts)
- **310000** - Paid-In Capital or Surplus (equity parent; holds only 310500 Additional Paid-In Capital, no partner accounts)
- **100000** - Capital - Chase Bus Savings (6969) (coverage)
- **105001** - Capital - JPMorgan 100% US Treasury MM (coverage)

### Withholding Accounts
- **219500** - Additional Partner Withholding (liability parent)
- **260xxx** - Individual partner withholding accounts (children of 219500)
- **101000** - Withholding - Chase Checking 2358 (coverage)
- **105002** - Withholding - JPMorgan US GOV MM (coverage)

### Other Accounts
- **214000** - GP Payable
- **104000** - Operating - TOTAL BUS CHK (3103)

## Development

```bash
cd fortium-qbo
source ../venv/bin/activate
uvicorn app.main:app --reload
```

### Running tests

`pytest` and `pytest-asyncio` live in `fortium-qbo/requirements-dev.txt` (transitively pulls in `requirements.txt`). The test suite imports `app.config.Settings()`, which validates `APP_SECRET_KEY` (min 32 chars), `GOOGLE_CLIENT_ID`, and `GOOGLE_CLIENT_SECRET` at import time, so they must be set even though tests stub all network calls.

From the repo root with the root venv activated:

```bash
source venv/bin/activate
pip install -r fortium-qbo/requirements-dev.txt   # one-time
APP_SECRET_KEY=$(python3 -c "print('a'*32)") \
  GOOGLE_CLIENT_ID=test \
  GOOGLE_CLIENT_SECRET=test \
  pytest fortium-qbo/tests/ -v
```

CI (`.github/workflows/ci.yml`) sets the same dummies on the `test` job. Render deploys are handled by Render's own GitHub auto-deploy (the workflow no longer pings a deploy hook).

### Legacy Scripts (root directory)
These use the deprecated root `.env` and **no longer work**:
- `qbo_client_deprecated.py`, `trial_balance.py`, `refresh_token.py`, etc.
