# PRD: Incremental sync — knowing what changed without pulling everything

**Document ID:** PRD-2026-7baa159c
**Label:** prd-incremental-sync
**Issue:** [fpqbo#33](https://github.com/bautrey/fpqbo/issues/33)
**Project:** fortium-qbo
**Date:** 2026-09-21 (refined 2026-12-05)
**Status:** Locked (Burke, 2026-12-05)
**Version:** 1.0.2
**Scale Depth:** LIGHT
**Total Requirements:** 9
**Readiness Score:** 4.5

---

## PRD Health

| | |
|---|---|
| Must | 7 |
| Should | 2 |
| Could / Won't | 0 |
| AC coverage | 9/9 requirements (100%) |
| Risk flags | 4 |
| Dependencies | 8 edges |
| Constitution compliance | passed |
| Open clarifications | 1 (CDC limits, measured in the TRD) |

---

## Problem

Only `/api/invoices/`, `/api/bills/`, `/api/payments/` and `/api/purchases/` accept `start_date` / `end_date`, and those filter QuickBooks' `TxnDate`. Every other list endpoint is a full pull on every run. Journal entries is the worst of them: 2,767 rows (`X-Total-Count` for FOR-138, measured 2026-12-05), nightly, with no way to ask for only what moved.

**The performance framing understates it.** `TxnDate` is the date the transaction happened. `MetaData.LastUpdatedTime` is the date the record was last touched. A sync built on the first silently misses edits to old records — an invoice dated 2014 corrected yesterday never appears in any `TxnDate` window a nightly job would ask for. So the four endpoints that do filter today are the ones most likely to lose data for a consumer that trusts them for sync, and nothing in the response says so.

That is a correctness problem wearing a performance problem's clothes, and it is why this is a PRD rather than a parameter.

## Who feels it

- **gbrain's `spend` and `qbo` adapters** — existing consumers (confirmed by Burke 2026-12-05), which refuse a non-array response body. The local gbrain checkout does not reference this service, so their client is not in that tree.
- **Every other caller of the list endpoints** — pipeline, fortiumtax, FortiumHermes, PartnerConnect and payouts (the key table in `CLAUDE.md`), plus talent (its own key since 2026-11-24), all read a bare JSON array too. Together with gbrain, that constrains every option here.
- **Will Baccich's KPI site** — a new read-only consumer replacing CData. Its guide currently instructs him to pull journal entries in full nightly or filter client-side on the `MetaData.LastUpdatedTime` each row carries. That paragraph exists because the server cannot answer the question.
- **Whoever maintains this service** — today the honest advice to any new consumer is "pull everything and diff it yourself".

## Solution shape

Two mechanisms, deliberately, because they answer different questions.

**`GET /api/changes` — the sync route.** Wraps QuickBooks' Change Data Capture endpoint, which the installed SDK already exposes as `quickbooks.cdc.change_data_capture(classes, timestamp, qb=)`. One call returns every changed entity since a timestamp, across many entity types. It takes **second precision** (`qb_datetime_format` emits `2026-09-18T14:32:07`), which is what a sync running every fifteen minutes actually needs.

**`changed_since` on every list endpoint — the route that always works.** CDC has a documented lookback limit and covers a fixed entity list, so a caller outside that window, or asking for an entity CDC does not carry, still needs a per-entity filter. This is also what satisfies the uniform-contract requirement: a consumer never has to know which endpoints can answer "what changed".

CDC is the fast path. `changed_since` is the one that is always available.

## Goals

1. Incremental sync becomes possible at all, including edits to old records.
2. Journal entries stops being a full nightly pull (2,767 rows today).
3. Will's KPI site syncs without client-side filtering.
4. One uniform contract: every list endpoint answers "what changed since T".

## Non-goals

- Changing the response body shape. It stays a bare JSON array (every current caller reads one), exactly as the paging work left it.
- Deletions on the per-endpoint filter. A deleted row is not there for `changed_since` to match, so only `/api/changes` reports deletions (REQ-001, AC-001-3), and the guide says so (AC-008-2).
- Replacing `start_date` / `end_date`. Those answer a reporting question and keep their current meaning.

---

## Requirements

### Feature area: the sync endpoint

### REQ-001: A single call returns everything that changed since a timestamp
**Priority:** Must · **Complexity:** Medium

`GET /api/changes?company_id={id}&since={timestamp}` returns the entities QuickBooks reports as changed since `since`, grouped by entity type. Backed by the SDK's `change_data_capture`.

- AC-001-1: Given a company with an invoice edited at 14:20 and nothing else touched, when a caller requests `since=2026-09-18T14:00:00Z`, then the response contains that invoice and no unedited records.
- AC-001-2: Given a `since` value outside the window QuickBooks accepts, when the request is made, then the response carries QuickBooks' own refusal rather than an empty result that looks like "nothing changed". [RISK: an empty 200 here is indistinguishable from a genuine no-change answer, which is the failure Article II names]
- AC-001-3: Given an invoice deleted at 14:20, when a caller requests `since=2026-09-18T14:00:00Z`, then the response reports that invoice's deletion, marked as deleted, using QuickBooks' own deleted status rather than omitting it.

### REQ-002: The caller chooses which entity types to ask about
**Priority:** Should · **Complexity:** Low

`GET /api/changes` accepts an `entities` parameter naming the types to include, defaulting to the CDC-supported types this service already exposes as list endpoints (Burke, 2026-12-05), so a caller only receives shapes it can also re-read one by one. A type outside that set is returned only when the caller names it.

- AC-002-1: Given `entities=Invoice,Bill`, when the request is made, then only those two types appear in the response and other changed types are absent.
- AC-002-2: Given no `entities` parameter, when the request is made, then every type in the response has a list endpoint in this service.

### REQ-003: The response says which timestamp to use next
**Priority:** Must · **Complexity:** Low

The response carries the watermark a caller should pass as `since` on its next run, so the caller never has to derive it from row contents or its own clock.

- AC-003-1: Given any successful response, when the caller reads the documented watermark field or header, then passing that value as `since` on the next call returns changes from that point without a gap.
- AC-003-2: Given a caller that re-uses the *previous* watermark, when it calls again, then it receives an overlapping rather than a gapped result — the contract errs toward re-delivery, never toward silence. [RISK: a watermark taken at response time rather than request time opens a gap for anything edited mid-call]

### Feature area: per-endpoint filtering

### REQ-004: Every list endpoint accepts `changed_since`
**Priority:** Must · **Complexity:** Medium

Every `/api/*` endpoint returning an array accepts `changed_since`, filtering on `MetaData.LastUpdatedTime`. Uniform — no endpoint exempt without a stated argument, per constitution Article VI.

- AC-004-1: Given any list endpoint and a `changed_since` in the past, when a record is edited after that time, then it appears in the response and unedited records do not.
- AC-004-2: Given an endpoint that cannot support the filter, when a caller supplies `changed_since`, then the refusal is explicit rather than the parameter being silently ignored. [RISK: an ignored filter returns a full pull that looks like a filtered one — the exact "200 that looks whole" shape Article II is about]

### REQ-005: `changed_since` composes with paging
**Priority:** Must · **Complexity:** Medium

`changed_since` and `offset` work together, and the paging headers (`X-Total-Count`, `X-Has-More`, `X-Next-Offset`, `X-Result-Count`, `X-Result-Offset`) keep the meaning the paging work gave them: `X-Total-Count` counts the *filtered* set, not the whole entity, and a COUNT that contradicts the rows in hand is still discarded as #44 requires.

- AC-005-1: Given 1,500 records changed since T and a default page size, when a caller pages with `changed_since=T`, then `X-Total-Count` reports the filtered total and `X-Has-More` walks the caller through only changed rows.

### REQ-006: `start_date` / `end_date` keep meaning transaction date
**Priority:** Must · **Complexity:** Low

The existing parameters are untouched and continue to filter `TxnDate` where a transaction date exists. `changed_since` is a separate concept and the documentation states the difference plainly.

- AC-006-1: Given an invoice dated 2014 and edited today, when a caller filters `start_date=today`, then the invoice is absent; when the same caller filters `changed_since=today`, then it is present.

### Feature area: precision and honesty

### REQ-007: A timestamp filter is honoured to better than day precision
**Priority:** Must · **Complexity:** Medium

`changed_since` compares at timestamp precision. `app/utils/qbo_query.date_bound` currently truncates to a day — `date_bound("MetaData.LastUpdatedTime", ">=", datetime(2026,9,18,14,32,7))` emits `>= '2026-09-18'` — so a sync running at 14:32 would re-pull everything edited since midnight on every run.

- AC-007-1: Given `changed_since=2026-09-18T14:32:07Z`, when the query reaches QuickBooks, then the emitted clause carries the time component and not just the date.
- AC-007-2: Given a record edited at 09:00 and a `changed_since` of 14:00 the same day, when the caller filters, then that record is absent.
- AC-007-3: Given the existing `start_date` / `end_date` callers, when the timestamp work lands, then the clauses they emit are byte-identical to today's. Whether that comes from extending `date_bound` or from a separate builder is the TRD's decision.

### REQ-009: A timestamp always says which timezone it is in
**Priority:** Must · **Complexity:** Low

`since` and `changed_since` accept ISO 8601 with an explicit UTC offset (`2026-09-18T14:32:07Z` or `2026-09-18T14:32:07-05:00`) and pass that offset on to QuickBooks. The installed SDK's `qb_datetime_format` formats with `%Y-%m-%dT%H:%M:%S` and drops any `tzinfo`, so a value handed to it unchanged reaches QuickBooks with no offset, and QuickBooks reads it in a zone the caller did not choose. That shifts the window by hours with nothing in the response to show it. A value with no offset is refused, per Article II.

- AC-009-1: Given `changed_since=2026-09-18T14:32:07` with no offset, when the request is made, then the response is 400 naming the missing offset, and no QuickBooks call is made.
- AC-009-2: Given `changed_since=2026-09-18T19:32:07Z` and a record edited at `2026-09-18T14:40:00-05:00`, when the caller filters, then the record is present, because the two times are compared as instants. [RISK: the SDK's helper strips the offset, so the clause has to be built by this service rather than by `qb_datetime_format`]

### REQ-008: Both mechanisms are documented against each other
**Priority:** Should · **Complexity:** Low

The API guide states when to use `/api/changes` and when to use `changed_since`, and reissues the section that currently tells a consumer to filter client-side.

- AC-008-1: Given the reissued guide, when a reader looks for how to sync incrementally, then the answer names `/api/changes` first and does not instruct client-side filtering.
- AC-008-2: Given the reissued guide, when a reader looks up `changed_since`, then it states that deletions never appear there and points to `/api/changes` for them.

---

## Acceptance criteria summary

| REQ | Description | Priority | Complexity | ACs |
|---|---|---|---|---|
| REQ-001 | One call returns everything changed since T, deletions included | Must | Medium | 3 |
| REQ-002 | Caller chooses entity types | Should | Low | 2 |
| REQ-003 | Response carries the next watermark | Must | Low | 2 |
| REQ-004 | Every list endpoint accepts `changed_since` | Must | Medium | 2 |
| REQ-005 | `changed_since` composes with paging | Must | Medium | 1 |
| REQ-006 | `start_date`/`end_date` still mean TxnDate | Must | Low | 1 |
| REQ-007 | Timestamp precision, not day | Must | Medium | 3 |
| REQ-008 | Both mechanisms documented against each other | Should | Low | 2 |
| REQ-009 | Timestamps carry an explicit offset | Must | Low | 2 |

## Dependency map

- REQ-004 depends on REQ-007 — a day-precision filter does not deliver the goal, so precision lands first or with it.
- REQ-005 depends on REQ-004.
- REQ-003 depends on REQ-001.
- REQ-002 depends on REQ-001.
- REQ-008 depends on REQ-001 and REQ-004 — the guide cannot be written until both shapes are settled.
- REQ-001 depends on REQ-009, and REQ-007 depends on REQ-009 — a timestamp without a defined zone cannot be compared at any precision.

**Implementation clusters:** REQ-009 is shared and lands with whichever cluster goes first. REQ-001/002/003 (the CDC endpoint) and REQ-004/005/006/007 (the per-endpoint filter) are independent of each other and can land as separate PRs. REQ-008 comes last.

## Open clarifications

Settled 2026-12-05: the REQ-002 default (the types this service lists), deletions (`/api/changes` reports them), gbrain (still a consumer), and `date_bound` versus a new builder (the TRD decides, under AC-007-3).

1. CDC's real lookback window and supported entity list are **not yet measured**. Both were taken from Intuit's documentation reputationally, not verified against a live call. Constitution Article VII says to state that rather than assert it. The TRD measures them with a live call against sandbox company 5 before any design depends on them.

## Readiness scorecard

| Dimension | Score | Note |
|---|---|---|
| Completeness | 5 | Both mechanisms covered; deletions reported by `/api/changes` and documented as absent from `changed_since` |
| Testability | 5 | Every AC is a request/response assertion; REQ-006's is a single record observed two ways |
| Clarity | 4 | Two mechanisms could read as redundant without the "fast path / always works" framing |
| Feasibility | 4 | CDC is already in the SDK; the unknown is its lookback window, open clarification 1 |
| **Overall** | **4.5** | **PASS** |

## Constitution compliance

- **Article II** — REQ-001's AC-001-2 and REQ-004's AC-004-2 both exist to stop a filtered-looking result that is actually a full pull or an empty refusal. REQ-005 keeps `X-Total-Count` meaning the filtered set, so the header cannot overstate completeness.
- **Article VI** — REQ-004 makes the filter uniform across every list endpoint, and AC-004-2 requires any exemption to refuse explicitly rather than ignore the parameter.
- **Article VII** — open clarification 1 records that CDC's limits are unmeasured rather than asserting them.
- **Article II (again)** — REQ-009 refuses a timestamp with no offset instead of letting QuickBooks pick a zone and shift the window silently.

Recorded: **Constitution compliance: passed**.

## Changelog

**1.0.2 (2026-12-05), refine-prd interview pass.** Burke's answers:
- REQ-002: `/api/changes` defaults to the CDC types this service already lists (AC-002-2 added).
- Deletions move from non-goal to REQ-001: `/api/changes` reports them (AC-001-3). The guide states that `changed_since` never shows them (AC-008-2).
- gbrain stays listed as a consumer.
- `date_bound` versus a new builder goes to the TRD, constrained by AC-007-3 (existing clauses byte-identical).
- Open clarifications: 1, CDC's lookback and entity list, which the TRD measures.
- Readiness: Completeness 5 (deletions now covered), Testability 5, Clarity 4, Feasibility 4, overall 4.5 (was 4.25).

**1.0.1 (2026-12-05), refine-prd foreman pass.** Facts re-derived against main at a07baaa and production:
- `/api/purchases/` also filters `TxnDate` now, so four endpoints take `start_date` / `end_date`, not three.
- Journal entries: 2,767 rows (`X-Total-Count`, FOR-138), up from 2,681.
- REQ-005 names the full paging header set as shipped (`X-Next-Offset`, `X-Result-Count`, `X-Result-Offset` added) and keeps #44's rule that a contradicting COUNT is discarded.
- Added REQ-009 (Must). The SDK's `qb_datetime_format` drops `tzinfo`, so timestamps need an explicit offset, and a value without one is refused.
- The gbrain consumer claim could not be verified locally. "Who feels it" now names the callers in the key table, and the gbrain question is clarification 5.
- REQ-007's `date_bound` claim was re-checked: it still truncates to the day (`qbo_query.py:175`). The SDK still exposes `quickbooks.cdc.change_data_capture`. Readiness re-scored at 4.25, unchanged: REQ-009 closes a gap but adds one open question.
