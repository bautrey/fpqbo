# TRD: Incremental sync — `changed_since` on every list endpoint, and `GET /api/changes`

**Document ID:** TRD-2026-7baa159c
**Label:** trd-incremental-sync
prd_reference: docs/PRD/PRD-2026-7baa159c-incremental-sync.md
**PRD Version:** 1.0.2 (Locked, Burke, 2026-12-05)
**Source-Issue:** [fpqbo#33](https://github.com/bautrey/fpqbo/issues/33)
**Kind:** trd
**Version:** 1.0.3
**Status:** Draft
**Date:** 2026-12-05
**Design Readiness Score:** 4.25
**Constitution compliance:** passed

---

## Architecture Decision

Brownfield. The PRD fixes the shape (two mechanisms, bare-array bodies, explicit offsets), and the codebase fixes the seams, so no options vote was needed:

- **Timestamps get their own builder.** `date_bound` (`app/utils/qbo_query.py:149`) stays byte-for-byte as it is. A new `timestamp_bound(field, operator, value)` sits beside it and refuses a naive `datetime`. This settles PRD AC-007-3 by construction: the `start_date` / `end_date` path never touches new code, so its clauses cannot change. Extending `date_bound` with a precision switch was the alternative; it was rejected because every one of the five TxnDate call sites (four endpoints) would then route through a function whose behaviour now depends on a flag.
- **The offset reaches QuickBooks without `qb_datetime_format`.** The SDK's `quickbooks.cdc.change_data_capture` runs a `datetime` through `qb_datetime_format`, which drops `tzinfo`, but a *string* passes through unchanged. The lower-level `QuickBooks.change_data_capture(entity_string, changed_since)` (`quickbooks/client.py:151`) takes the string straight into the `changedSince` query parameter. The service builds that string itself, from an aware `datetime`, and calls the client method directly. The raw call also keeps each object's `status` field, which is where QuickBooks marks a deletion and which the SDK's `from_json` wrapping is not relied on to keep.
- **`/api/changes` returns a bare array.** One row per changed entity: `{"entity": "Invoice", "id": "142", "deleted": false, "record": {...}}`. The watermark travels in the `X-Changes-Watermark` header. Every consumer already reads a bare array (PRD "Who feels it"), and gbrain refuses anything else, so a grouped object body would have been the only non-array response under `/api/`.
- **The five list routes that cannot filter refuse instead of ignoring.** FastAPI drops an undeclared query parameter without a word, which is exactly AC-004-2's failure. So those five routes declare `changed_since` and answer 422 naming why, and a registry guard (the same shape as the paging guard in `tests/test_result_paging.py:1191`) fails if any array route neither filters nor refuses.

## System Architecture

### Components

| Component | File | New / changed | Role |
|---|---|---|---|
| `parse_timestamp_param` | `app/utils/query_dates.py` | new | Parses `since` / `changed_since`; requires an explicit offset; same error shape as `parse_date_param` |
| `timestamp_bound` | `app/utils/qbo_query.py` | new | `MetaData.LastUpdatedTime >= '2026-09-18T14:32:07-05:00'` from an aware `datetime`; refuses naive values and subclasses the way `date_bound` does |
| `all_of` | `app/utils/qbo_query.py` | new | Joins non-None clauses with ` AND `; returns None for none. Replaces nothing; `_txn_date_clause` keeps its own join |
| list service methods (30) | `app/services/qbo_service.py` | changed | Each gains `changed_since: datetime \| None = None` and passes `all_of(existing_clause, timestamp_bound(...))` to `_fetch_page` |
| list routers (30) | `app/routers/*.py` | changed | Each declares `changed_since`, parses it before the `try` (the pattern at `bills.py:62`), and passes it down |
| refusing routes (5 in PR 1, 6 with `/api/changes` in PR 2) | `recurring.py`, `reference.py`, `bill_payments.py`, `vendors.py`, `accounts.py`; `changes.py` (TRD-007) | changed | Declare `changed_since`; 422 when present |
| `get_changes` | `app/services/qbo_service.py` | new | Raw CDC call, row flattening, deletion marking, cap detection |
| `/api/changes` router | `app/routers/changes.py` | new | `since`, `entities`, watermark header, QuickBooks refusal passthrough |
| `CDC_DEFAULT_ENTITIES` | `app/services/qbo_service.py` | new | The default `entities` set: CDC-supported types that also have a list endpoint here (PRD REQ-002) |

The 30 filtering routes are every GET under `/api/` returning an array that takes `offset` today, enumerated with the paging guard's own `_api_list_routes()` on 2026-12-05: 35 array routes, 30 with `offset`. The five without are `/api/recurring-transactions/`, `/api/reference/exchange-rates`, `/api/bill-payments/by-bill/{bill_id}`, `/api/vendors/lookup` and `/api/accounts/lookup`.

### Data flow: `changed_since` on a list endpoint

1. Router parses `changed_since` with `parse_timestamp_param` before the `try`, so a bad value cannot be rewritten into a 500.
2. Service builds `all_of(<existing clause>, timestamp_bound("MetaData.LastUpdatedTime", ">=", changed_since))`.
3. `_fetch_page` runs the query and the COUNT with the same clause, so `X-Total-Count` counts the filtered set and #44's `_trustworthy_total` keeps discarding a COUNT that contradicts the rows (REQ-005).

### Data flow: `GET /api/changes`

1. Router records `request_start = now(UTC)` before anything else, then parses `since` (required) and `entities` (optional, comma-separated, each checked against the known set; an unknown name is refused, never dropped).
2. Service calls `client.change_data_capture(",".join(entities), since_text)` through `_to_thread_with_retry` (a read; a retry cannot change anything). `since_text` is the aware `datetime` rendered with its offset.
3. Each object in `CDCResponse[0].QueryResponse[*].<Entity>` becomes one row. `deleted` is true when the object's `status` is `"Deleted"`, and the row keeps whatever QuickBooks sent in `record` (Article IV).
4. **Cap detection.** Intuit's CDC guide caps one CDC response at 1,000 objects in total, across every entity asked for (stated by Intuit, not measured here; corrected from "per entity" in PR #101). If the answer reaches the cap, the service raises and the router answers 503 listing the count per entity and telling the caller to split `entities` across calls, or to page `changed_since` on the list endpoint of a type that reaches the cap alone. A capped answer is never returned as if it were whole (Article II).
5. **QuickBooks refusals pass through.** A `since` beyond the lookback window comes back as QuickBooks' own fault. The service hands the `QuickbooksException` to the existing `qbo_refusal` (`app/services/qbo_service.py:179`), the same mapping `run_qbo_write` uses: 400 or 409 with QuickBooks' text, or 503 for a throttle (code 3001). `qbo_refusal` matches exact types only and returns None for any SDK subclass, so the service then re-raises the original exception and the route answers 500. Either way AC-001-2's "refusal, not an empty result" holds whatever the window turns out to be. TRD-008 records which exception class an out-of-window `since` actually raises.
6. **Watermark.** `X-Changes-Watermark` is `request_start - 120 seconds`, ISO 8601 in UTC with an explicit `Z`. It is taken before the call, so an edit landing during the call is redelivered on the next run rather than skipped (AC-003-2). The 120-second overlap covers clock skew between Render and Intuit, which nothing here measures. Redelivery is the documented contract.

### Integration points

- QuickBooks Online `GET /v3/company/{realm}/cdc?entities=...&changedSince=...` (via the SDK client's `get`, so token refresh and retry classification are unchanged).
- QuickBooks query `WHERE MetaData.LastUpdatedTime >= '<offset timestamp>'` on the 30 entities.
- No schema change and no new persistence. No new third-party integration, no auth change: the threat-model skill does not apply.

### What is measured and what is believed (Article VII)

| Fact | Status | Where it gets settled |
|---|---|---|
| Raw `client.change_data_capture` passes the timestamp string through unchanged | Read from the installed SDK source, 2026-12-05 | — |
| 35 array routes, 30 with `offset` | Measured with `_api_list_routes()`, 2026-12-05 | — |
| CDC lookback window (Intuit says 30 days) | **Believed.** A probe via a Render one-off job was attempted on 2026-12-05; the job ran but Python output never reached Render's log API, so nothing was read | TRD-008, against sandbox company 5 |
| CDC entity list | **Believed** (Intuit's list) | TRD-008 |
| CDC cap of 1,000 objects per response, all entities together (Intuit's CDC guide) | **Believed** | TRD-008 records whether sandbox can reach it; the 503 path is tested with fakes either way |
| A deleted object arrives in CDC with `status: "Deleted"` | **Believed** (Intuit's documentation) | TRD-008 records whether a deleted object appears in sandbox's window. No task deletes anything to create one: that would be a write |
| QuickBooks accepts `LastUpdatedTime` with a non-UTC offset in a query and compares it as an instant | **Believed** | TRD-005, against sandbox company 5 |

## Master Task List

### PR 1: Timestamps that say their zone, and `changed_since` on every list endpoint

**Shippable State:** A caller can pass `changed_since=<ISO 8601 with offset>` to any of the 30 paged list endpoints and get only the records edited since then, paged and counted, while the five endpoints that cannot filter refuse the parameter with a 422 instead of ignoring it.

- [ ] **TRD-001**: Add `parse_timestamp_param(value, *, field)` to `app/utils/query_dates.py`. Accepts ISO 8601 with `Z` or `±HH:MM`; refuses a value with no offset and a date-only value, naming the missing offset, in the same error shape `parse_date_param` raises. (2h) [satisfies REQ-009]
  - Validates PRD ACs: AC-009-1
  - Implementation AC:
    - [ ] Given `2026-09-18T14:32:07` (no offset), when parsed, then it raises with a message containing "offset" and the field name.
    - [ ] Given `2026-09-18T14:32:07Z` and `2026-09-18T14:32:07-05:00`, when parsed, then both return aware `datetime`s equal to the same instant they name.
    - [ ] Given `2026-09-18`, when parsed, then it raises (a date has no time, so no instant).
- [ ] **TRD-001-TEST**: Unit tests for `parse_timestamp_param`. (1h) [verifies TRD-001] [satisfies REQ-009] [depends: TRD-001]
  - Validates PRD ACs: AC-009-1
  - Test AC:
    - [ ] Scenario: naive timestamp refused -- Given `changed_since=2026-09-18T14:32:07` with no offset, When the request is made, Then the response is 422 naming the missing offset and the fake QBO client records zero calls.
- [ ] **TRD-002**: Add `timestamp_bound(field, operator, value)` and `all_of(*clauses)` to `app/utils/qbo_query.py`. `timestamp_bound` rebuilds the value from its integer fields plus `utcoffset()` (the `date_bound` subclass rule), renders `YYYY-MM-DDTHH:MM:SS±HH:MM`, and refuses a naive value or a non-`datetime`. `date_bound` is not edited. (2h) [satisfies REQ-007] [satisfies REQ-009] [depends: TRD-001]
  - Validates PRD ACs: AC-007-1, AC-007-3
  - Implementation AC:
    - [ ] Given an aware `datetime(2026,9,18,14,32,7, tzinfo=-05:00)`, when built, then the clause is `MetaData.LastUpdatedTime >= '2026-09-18T14:32:07-05:00'`.
    - [ ] Given a naive `datetime`, when built, then `QboQueryError` is raised.
    - [ ] Given `all_of(None, "A", None, "B")`, when joined, then the result is `A AND B`, and `all_of(None)` is None.
- [ ] **TRD-002-TEST**: Builder tests, plus a golden test that `_txn_date_clause` output for a fixed set of bounds is byte-identical to the strings it emits on main at 2031a3c. (1.5h) [verifies TRD-002] [satisfies REQ-007] [depends: TRD-002]
  - Validates PRD ACs: AC-007-1, AC-007-3
  - Test AC:
    - [ ] Scenario: time component reaches the query -- Given `changed_since=2026-09-18T14:32:07Z`, When the query is built, Then the emitted clause carries `14:32:07` and not only the date.
    - [ ] Scenario: existing date callers unchanged -- Given the `start_date` / `end_date` bounds used by the four TxnDate endpoints, When the clauses are built after this PR, Then they equal the strings recorded from main byte for byte.
- [ ] **TRD-003**: Thread `changed_since` through the 30 paged list routes and their service methods. Each router declares `changed_since: str | None = Query(None, ...)`, parses it before the `try`, and passes the aware `datetime` down; each service method combines it with its existing clause via `all_of`. `start_date` / `end_date` keep filtering `TxnDate` untouched. (6h) [satisfies REQ-004] [satisfies REQ-005] [satisfies REQ-006] [satisfies REQ-007] [depends: TRD-002]
  - Validates PRD ACs: AC-004-1, AC-005-1, AC-006-1, AC-007-2
  - Implementation AC:
    - [ ] Given any of the 30 routes and `changed_since`, when called, then the WHERE clause the fake client receives contains the `LastUpdatedTime` bound and any pre-existing clause (Active, TxnDate, DocNumber) joined with AND.
    - [ ] Given `changed_since` with `offset=1000`, when called, then the COUNT and the page query carry the same clause.
- [ ] **TRD-003-TEST**: Extend the parametrised lists in `tests/test_result_paging.py` (`LIST_METHODS`, `ENDPOINTS`) so every paged route is exercised with `changed_since`. Add an ablation: dropping the bound from one service method must turn that endpoint's case red. (4h) [verifies TRD-003] [satisfies REQ-004] [satisfies REQ-005] [satisfies REQ-006] [satisfies REQ-007] [depends: TRD-003]
  - Validates PRD ACs: AC-004-1, AC-005-1, AC-006-1, AC-007-2
  - Test AC:
    - [ ] Scenario: only edited records return -- Given a fake company where one record's LastUpdatedTime is after T and others before, When a caller filters `changed_since=T` on any list endpoint, Then the clause sent selects on LastUpdatedTime and the edited record is the one returned.
    - [ ] Scenario: paging counts the filtered set -- Given 1,500 records changed since T and the default page size, When a caller pages with `changed_since=T`, Then `X-Total-Count` is 1,500 and `X-Has-More` walks only the changed rows.
    - [ ] Scenario: TxnDate and LastUpdatedTime stay separate -- Given an invoice dated 2014 and edited today, When the caller filters `start_date=today`, Then the TxnDate clause excludes it; When the caller filters `changed_since=today`, Then the LastUpdatedTime clause includes it.
    - [ ] Scenario: same-day earlier edit excluded -- Given a record edited at 09:00 and `changed_since` of 14:00 that day, When filtered, Then the clause compares at seconds precision and the record is not selected.
- [ ] **TRD-004**: The five non-filtering array routes declare `changed_since` and answer 422 when it is present: `/api/recurring-transactions/` and `/api/reference/exchange-rates` (their rows carry no top-level `Id` to order by, #42, and their service methods take no clause), and the three bounded routes (bounded by a bill or by one name, so "changed since" has no meaning there). Add a registry guard: every array GET under `/api/` either filters on `changed_since` or is in `CHANGED_SINCE_REFUSED` with its argument written beside it. (2h) [satisfies REQ-004] [depends: TRD-003]
  - Validates PRD ACs: AC-004-2
  - Implementation AC:
    - [ ] Given `/api/reference/exchange-rates?changed_since=...`, when called, then the response is 422 naming the parameter, and no QBO call is made.
    - [ ] Given a new array route added without `changed_since`, when the suite runs, then the guard fails naming the route.
- [ ] **TRD-004-TEST**: Guard test plus one refusal test per refusing route. Ablate the guard: removing one route's declaration must fail it. (1.5h) [verifies TRD-004] [satisfies REQ-004] [depends: TRD-004]
  - Validates PRD ACs: AC-004-2
  - Test AC:
    - [ ] Scenario: unsupported filter refused, never ignored -- Given an endpoint that cannot support the filter, When a caller supplies `changed_since`, Then the response is 422 and the body is not a full pull.
- [ ] **TRD-005**: Post-deploy measurement on sandbox company 5 (read-only GETs with the `fpqbo-api-key-sandbox` key, read inside a script and never printed): call `/api/vendors/` with the same instant written as `Z`, `-08:00` and `+05:00`, and record that the three answers are identical. If they differ, QuickBooks is not comparing as instants, and the PR's fix is to normalise to UTC in `timestamp_bound` before merge. Record the result in the PR body. (1h) [satisfies REQ-009] [depends: TRD-003]
  - Validates PRD ACs: AC-009-2
  - Implementation AC:
    - [ ] Given one instant in three offsets, when each is sent as `changed_since`, then the returned Id sets are equal, recorded with the command and its exit code.
- [ ] **TRD-005-TEST**: Unit test that `changed_since=2026-09-18T19:32:07Z` and `2026-09-18T14:32:07-05:00` produce clauses naming the same instant, and that a record at `14:40:00-05:00` falls inside it on a fake that compares instants. (1h) [verifies TRD-005] [satisfies REQ-009] [depends: TRD-005]
  - Validates PRD ACs: AC-009-2
  - Test AC:
    - [ ] Scenario: offsets compared as instants -- Given `changed_since=2026-09-18T19:32:07Z` and a record edited at `2026-09-18T14:40:00-05:00`, When the caller filters, Then the record is present.

### PR 2: `GET /api/changes`, deletions included, and the guide

**Shippable State:** A caller can ask `GET /api/changes?company_id=N&since=T` for everything QuickBooks recorded as changed or deleted since T, across the default entity set or the types it names, and gets back the watermark to pass next time; the API guide tells it when to use this and when to use `changed_since`.

- [ ] **TRD-006**: `QBOService.get_changes(company_id, since, entities)`: raw `client.change_data_capture` through `_to_thread_with_retry`; flatten to `{entity, id, deleted, record}` rows; `deleted` from `status == "Deleted"`; raise `QboUnavailable`-class 503 when the whole answer reaches `CDC_RESPONSE_CAP` (1,000); pass a `QuickbooksException` to `qbo_refusal` (`app/services/qbo_service.py:179`) and raise what it returns, or re-raise the original when it returns None (an exception subclass `qbo_refusal` does not map), so a refusal is never an empty 200 and there is no second copy of the code-range rule. Define `CDC_DEFAULT_ENTITIES` as the CDC-supported types with a list endpoint here. (4h) [satisfies REQ-001] [satisfies REQ-002] [depends: TRD-002]
  - Validates PRD ACs: AC-001-1, AC-001-2, AC-001-3, AC-002-2
  - Implementation AC:
    - [ ] Given a fake CDC response with one Invoice and one deleted Bill, when flattened, then two rows come back and only the Bill has `deleted: true`.
    - [ ] Given an answer of exactly `CDC_RESPONSE_CAP` objects across its groups, when flattened, then the service raises and returns no rows.
    - [ ] Given a QuickBooks fault for a `since` outside the window, when called, then the error `qbo_refusal` returns carries QuickBooks' message text.
    - [ ] Given an SDK exception subclass `qbo_refusal` does not map, when called, then the original exception propagates and no rows are returned.
- [ ] **TRD-006-TEST**: Service tests with a fake client that records the `changedSince` string it received. Ablations: drop the cap check, drop the `deleted` mapping, route the timestamp through `qb_datetime_format`; each must turn its test red. (3h) [verifies TRD-006] [satisfies REQ-001] [satisfies REQ-002] [depends: TRD-006]
  - Validates PRD ACs: AC-001-1, AC-001-2, AC-001-3, AC-002-2
  - Test AC:
    - [ ] Scenario: one edited invoice returned -- Given a company with an invoice edited at 14:20 and nothing else touched, When a caller requests `since=2026-09-18T14:00:00Z`, Then the response holds that invoice and no other rows.
    - [ ] Scenario: window refusal is not "nothing changed" -- Given a `since` QuickBooks refuses, When the request is made, Then the response is QuickBooks' refusal as a 4xx, not an empty 200.
    - [ ] Scenario: deletion reported -- Given an invoice deleted at 14:20, When a caller requests `since=2026-09-18T14:00:00Z`, Then a row for that invoice carries `deleted: true`.
    - [ ] Scenario: default set has list endpoints -- Given no `entities`, When the request is made, Then every entity name in the CDC call has a list route under `/api/`.
- [ ] **TRD-007**: `app/routers/changes.py`, mounted at `/api/changes` with `dependencies=[Depends(verify_api_key)]` (the `app/routers/bills.py:28` pattern), so a key reaches only its own company and a mismatched `company_id` is refused before any QuickBooks call. Records `request_start` first; `since` required via `parse_timestamp_param`; `entities` optional, each checked against the CDC-supported set (unknown names answer 422, never silently dropped); sets `X-Changes-Watermark` to `request_start - 120s` in UTC; returns the bare row array. Add `/api/changes` to the paging guard's `BOUNDED_ROUTES` with its argument (bounded by the window, and it raises at the cap rather than return a subset). Add it to `CHANGED_SINCE_REFUSED` too: it declares `changed_since` and answers 422 pointing the caller at `since`, so a caller who reaches for the list-endpoint name is told rather than ignored. (3h) [satisfies REQ-001] [satisfies REQ-002] [satisfies REQ-003] [satisfies REQ-009] [depends: TRD-006] [depends: TRD-004]
  - Validates PRD ACs: AC-002-1, AC-003-1, AC-003-2, AC-009-1
  - Implementation AC:
    - [ ] Given `entities=Invoice,Bill`, when called, then the CDC call names exactly those two.
    - [ ] Given any 200, when read, then `X-Changes-Watermark` is present, ends in `Z`, and is no later than the request's start.
    - [ ] Given `since` with no offset, when called, then the response is the TRD-001 refusal and no CDC call is made.
    - [ ] Given a key scoped to company 1 and `company_id=5`, when called, then the response is 403 and no CDC call is made.
- [ ] **TRD-007-TEST**: Router tests, including a fake clock that edits a record mid-call to prove the watermark redelivers it. (3h) [verifies TRD-007] [satisfies REQ-002] [satisfies REQ-003] [depends: TRD-007]
  - Validates PRD ACs: AC-002-1, AC-003-1, AC-003-2
  - Test AC:
    - [ ] Scenario: caller picks types -- Given `entities=Invoice,Bill`, When the request is made, Then only those two types appear in the response.
    - [ ] Scenario: watermark leaves no gap -- Given a successful response, When the caller passes `X-Changes-Watermark` as the next `since`, Then a record edited after the first call's start is returned by the second.
    - [ ] Scenario: reused watermark overlaps -- Given a caller that re-uses the previous watermark, When it calls again, Then it receives an overlapping result containing the earlier rows, never fewer.
- [ ] **TRD-008**: Post-deploy measurement on sandbox company 5 through `/api/changes` (read-only GETs): `since` at 29, 30, 31 and 35 days back, and each name in `CDC_DEFAULT_ENTITIES` alone. Record the lookback boundary, every name QuickBooks refuses, and the `status` value on any deleted object the window happens to contain (no delete is issued to make one), with commands and exit codes, in the PR body. A refused default name is removed from `CDC_DEFAULT_ENTITIES` in a follow-up commit on this PR before merge. (1h) [satisfies REQ-001] [satisfies REQ-002] [depends: TRD-007]
  - Validates PRD ACs: AC-001-2, AC-002-2
  - Implementation AC:
    - [ ] Given the deployed endpoint and sandbox company 5, when the probe runs, then the lookback boundary in days and the accepted entity list are recorded as measured values.
- [ ] **TRD-008-TEST**: A test pinning `CDC_DEFAULT_ENTITIES` to the measured list, so a later edit to either side fails until the other is re-measured. (0.5h) [verifies TRD-008] [satisfies REQ-002] [depends: TRD-008]
  - Validates PRD ACs: AC-002-2
  - Test AC:
    - [ ] Scenario: default set matches measurement -- Given the measured accepted list, When the suite runs, Then `CDC_DEFAULT_ENTITIES` equals it.
- [ ] **TRD-009**: Documentation. Add `GET /api/changes` and the `changed_since` parameter to the `CLAUDE.md` endpoint table, and reissue the incremental-sync section of Will's API guide (`reports/2026-09-17-fpqbo-api-guide-will.html`, outside git) as a new dated report: `/api/changes` first, client-side filtering removed, a line saying deletions appear only in `/api/changes`, and a line saying the watermark redelivers rows edited near it (AC-003-2), so a consumer must upsert by `entity` + `id` rather than append. An appending consumer double-counts dollar totals. (2h) [satisfies REQ-008] [depends: TRD-007]
  - Validates PRD ACs: AC-008-1, AC-008-2
  - Implementation AC:
    - [ ] Given the reissued guide, when searched for "client-side", then no instruction to filter client-side remains.
- [ ] **TRD-009-TEST**: `/loop-docs-review` over the `CLAUDE.md` diff, and a grep check of the reissued guide recorded in the PR body. (0.5h) [verifies TRD-009] [satisfies REQ-008] [depends: TRD-009]
  - Validates PRD ACs: AC-008-1, AC-008-2
  - Test AC:
    - [ ] Scenario: guide leads with the sync route -- Given the reissued guide, When a reader looks for how to sync incrementally, Then the answer names `/api/changes` first and does not instruct client-side filtering.
    - [ ] Scenario: deletions explained -- Given the reissued guide, When a reader looks up `changed_since`, Then it says deletions never appear there and points to `/api/changes`.
    - [ ] Scenario: redelivery explained -- Given the reissued guide, When a reader looks up `X-Changes-Watermark`, Then it says rows near the watermark arrive again and must be upserted by entity and id.

## Sprint Planning

Informational. PR 1 is 22h (critical path TRD-001 → 002 → 003 → 004, with 005 also off 003). PR 2 is 17h. TRD-006 needs only TRD-002, so the service work can start once PR 1's builder lands, but TRD-007 also needs TRD-004's `CHANGED_SINCE_REFUSED` guard, so PR 2 merges after PR 1. Longest chain: TRD-001 → 002 → 003 → 004 → 007 → 008, six implementation tasks, seven with TRD-008-TEST. Total 39h.

## Open Clarifications

None open. Settled 2026-12-06 by Burke: caller-input refusals answer **422**, matching every existing malformed date parameter (`parse_date_param` raises `RequestValidationError`, `app/utils/query_dates.py:55`), so one kind of mistake gets one status (Article VI). That covers a timestamp with no offset (TRD-001), an unknown `entities` name (TRD-007), and `changed_since` on the routes that cannot filter (TRD-004). **PRD AC-009-1's "400" is superseded by this decision.** Its substance stands: the refusal names the missing offset and no QuickBooks call is made.

Also settled by the PRD itself: REQ-001 says changes come "grouped by entity type", while the PRD's non-goals keep every response body a bare JSON array. The TRD follows the non-goal and expresses the grouping as the `entity` field on each row, so a caller groups with one key and gbrain still gets an array.

## Acceptance Criteria Traceability

| REQ-NNN | Description | Implementation Tasks | Test Tasks |
|---|---|---|---|
| REQ-001 | One call returns everything changed since T, deletions included | TRD-006, TRD-007, TRD-008 | TRD-006-TEST |
| REQ-002 | Caller chooses entity types; default is types listed here | TRD-006, TRD-007, TRD-008 | TRD-006-TEST, TRD-007-TEST, TRD-008-TEST |
| REQ-003 | Response carries the next watermark | TRD-007 | TRD-007-TEST |
| REQ-004 | Every list endpoint accepts `changed_since` or refuses it | TRD-003, TRD-004 | TRD-003-TEST, TRD-004-TEST |
| REQ-005 | `changed_since` composes with paging | TRD-003 | TRD-003-TEST |
| REQ-006 | `start_date` / `end_date` keep meaning TxnDate | TRD-003 | TRD-003-TEST |
| REQ-007 | Timestamp precision, existing clauses byte-identical | TRD-002, TRD-003 | TRD-002-TEST, TRD-003-TEST |
| REQ-008 | Both mechanisms documented against each other | TRD-009 | TRD-009-TEST |
| REQ-009 | Timestamps carry an explicit offset | TRD-001, TRD-002, TRD-005, TRD-007 | TRD-001-TEST, TRD-005-TEST |

Traceability check: 9 requirements covered, 0 uncovered, 0 orphaned annotations.

## Quality Requirements

- **Tests:** every PR proves itself by exit code, not by grepping output. Each ablation named in a `-TEST` task is run and its red result shown in the PR body (Article V).
- **Measurement:** TRD-005 and TRD-008 make read-only GETs, which Article I allows against production. They run against sandbox company 5 (key `fpqbo-api-key-sandbox`, listed in `CLAUDE.md`) so a probe's API quota and any surprise land on test books.
- **Refusals:** for the exception types `qbo_refusal` maps, QuickBooks' fault text reaches the caller after a `QBO refused: ` prefix; an unmapped subclass surfaces as a 500 (Article IV).
- **Performance:** a `changed_since` query costs the same one or two QuickBooks round trips as today's page. `/api/changes` is one CDC call.
- **Security:** no new auth surface. `since`, `changed_since` and `entities` reach QuickBooks only through validated builders (`timestamp_bound`, a fixed entity allow-list), never as caller text.

## Design Readiness Scorecard

| Dimension | Score | Note |
|---|---|---|
| Architecture completeness | 4 | Every component has an interface; the watermark overlap and the cap are stated as believed, not measured |
| Task coverage | 5 | All 9 REQs have implementation and test tasks; every PR ends in a user-visible state |
| Dependency clarity | 4 | Longest chain is 6 tasks (TRD-001 → 002 → 003 → 004 → 007 → 008), acyclic. Long because PR 2 stacks on PR 1, each link a real dependency |
| Estimate confidence | 4 | TRD-003 touches 30 routes mechanically; 6h assumes the parametrised test lists absorb most of the new cases |
| **Overall** | **4.25** | **PASS** |

## Constitution Compliance

- **Article I:** no task writes to any company. The two measurements are read-only and run on sandbox company 5.
- **Article II:** a refused filter answers 422 rather than a full pull, a capped CDC group answers 503 rather than a subset, and `X-Total-Count` counts the filtered set.
- **Article IV:** QuickBooks' refusal text reaches the caller.
- **Article V:** every new test carries a named ablation.
- **Article VI:** one contract across every array route (35 today, 36 once TRD-007 adds `/api/changes`), guarded mechanically, with each exception argued in writing.
- **Article VII:** the "measured and believed" table names what is not yet measured and which task measures it.
- **Article IX:** each PR stops at Burke's merge approval.

Articles III (writes) and VIII (tokens) are not touched: this TRD adds no write and changes no token handling.

Recorded: **Constitution compliance: passed**.

## Changelog

**1.0.3 (2026-12-06), docs-review fixes (PR #95).** TRD-007 now also depends on TRD-004, so PR 2 merges after PR 1; the longest chain is six tasks, not four. `[satisfies]` annotations now match the traceability matrix (TRD-002 and TRD-007 claim REQ-009; TRD-003 claims REQ-005/006/007; TRD-003-TEST claims REQ-007; TRD-008-TEST dropped from REQ-001's row). The PRD's "grouped by entity type" is recorded as resolved by its own bare-array non-goal. The Article I cite now says what the article says. TRD-009's guide must tell consumers to upsert by entity and id, because the watermark redelivers. Second review: TRD-006 re-raises when `qbo_refusal` returns None (it maps exact types only), and refusal status is stated as 400/409/503 rather than "4xx"; the chain is six implementation tasks, seven with its test; route counts say 35 today and 36 after PR 2, and five refusing routes plus `/api/changes`. The locked PRD's AC-009-1 still reads 400; Burke's 422 decision above supersedes it, and the PRD is left locked as written. Constitution Article I's stale sandbox-key sentence is #96.

**1.0.2 (2026-12-06), refine-trd interview pass.** Burke chose 422 for caller-input refusals, matching the existing date parameters. TRD-001, TRD-004 and TRD-007 now say 422, and QuickBooks' own refusals stay whatever `qbo_refusal` returns. PRD AC-009-1's "400" is recorded as superseded, with its substance kept. Open clarifications: 0. Tasks 18, hours 39, readiness 4.25, all unchanged.

**1.0.1 (2026-12-05), refine-trd foreman pass.** Citations re-checked against main at 2031a3c: `date_bound` at `qbo_query.py:149`, the `RequestValidationError` raise at `query_dates.py:55`, the parse-before-try comment at `bills.py:62`, the paging guard at `test_result_paging.py:1187`, `LIST_METHODS` and `ENDPOINTS` present, `QboUnavailable` in `app/exceptions.py`. Changes:
- TRD-006 and the data flow reuse `qbo_refusal` (`qbo_service.py:179`) instead of restating the code range.
- TRD-007 mounts behind `verify_api_key` and gains a 403 Implementation AC for a key aimed at another company.
- The deletion marker (`status: "Deleted"`) moved into the measured-and-believed table as believed. TRD-008 records it if sandbox's window holds a deletion, and issues no delete to make one.
- The 400-or-422 clarification now names every caller-input refusal it governs.
- Task count 18, unchanged. Hours 39, unchanged. Readiness 4.25, unchanged.
