# #89: a failure after a create's save() answers 500, not 400

## Defect
Every body-taking create (customer, account, item, vendor, bill, payment, bill
payment, journal entry, vendor credit, class) built the QBO object and called
`save()` in one thread closure, then ran `result.to_dict()` outside it. All of it
ran inside `run_qbo_write`, which answers KeyError/TypeError/ValueError with 400
"Invalid or missing field in <entity> payload". A KeyError from the SDK's
`from_json` inside `save()`, or from `to_dict()` afterwards, told the caller its
payload was bad when the record already existed in QuickBooks. payouts reads a 4xx
as "nothing created".

## Fix
- Split each create's closure: `_build()` returns the unsaved object, and runs
  where it did before. A bad payload still raises KeyError/TypeError there, so it
  still answers 400.
- `_save_new(save, label)` runs `save().to_dict()` in one `asyncio.to_thread` hop.
  A Fault QBO returned passes through unchanged: any SDK subclass, or the bare
  QuickbooksException with a code `qbo_refusal` maps. The bare class with any
  other code (10000 for an HTTP error or unreadable JSON, 0 for a local error)
  carries no Fault. That case, and anything else, becomes `QboWriteUnconfirmed`, which `run_qbo_write` does not
  classify as a payload error, so it reaches the logged 500 with a message that
  says the record may exist and the caller should re-read before retrying.
- No router changes.

## Tests
`tests/test_post_save_failure.py`, covering all 10 creates:
- After save, `to_dict` raises TypeError, KeyError or ValueError: 500. Each case
  asserts `save()` ran.
- `save()` itself raises KeyError: 500.
- The SDK's bare exception with code 10000 or 0: 500 with the re-read message. An
  auth Fault keeps its plain 500.
- Controls: a Ref with no `value` still answers 400 and never reaches save. A 6240
  refusal still answers 400 `QBO refused:`.

Red on main: 40 failed. The 10000/0 cases, added after /code-review high, failed
on the first fix commit. Green on the fix: the full suite passes.

## Out of scope
Update, void and activate paths have no request body (`has_body=False`, already
500) or don't use `run_qbo_write` (#86). The void re-read is #88.
