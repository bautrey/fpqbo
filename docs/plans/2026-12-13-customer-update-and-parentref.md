# Customer update and ParentRef creates (#113 batch B, #115)

CPO order (2026-12-13): batch B carries PartnerConnect's only named need,
customer update (FortiumPartners/partner-connect#906), and folds in the #115
fix with a red-first test for each QuickBooks refusal code.

## #115: ParentRef creates

The SDK's `Customer()` starts with `Job=False` and `Item()` with
`SubItem=False`; `to_json()` sends both, and QuickBooks refuses a create that
names a parent while saying it is not a child (2010 for a sub-customer, 6150
for a sub-item, both reproduced on sandbox company 5). A `ParentRef` now sends
the flag true; a top-level create sends neither. An explicit `SubItem` from the
caller is kept. Same shape as the `SubAccount` fix in #112.

## PATCH /api/customers/{id}

- Closed field list (`build_customer_patch`): names, `Notes`,
  `PrintOnCheckName`, `Active`, `PrimaryEmailAddr`, `PrimaryPhone`, `Mobile`,
  `BillAddr`, `ShipAddr`, `SalesTermRef`. Anything else is a 400 before any
  QuickBooks call. `CurrencyRef` is refused because QuickBooks will not change
  it once the customer has transactions; `ParentRef`/`Job` are refused because
  a change of hierarchy is not a field edit.
- Sparse update with the current SyncToken, through `_sparse_update`, which
  `_set_field` now delegates to. A no-op when every value is already there
  (a nested object matches when each key sent matches).
- 409 on a stale SyncToken, 400 on another QuickBooks refusal, 404 for an
  unknown id, as the vendor PATCH does.

## Tests

`tests/test_parentref_defaults.py` (red on ef5d0b1: 4 failed) and
`tests/test_customer_update.py` (red: ImportError on `build_customer_patch`).
Ablation: comparing a nested object by whole-dict equality turns
`test_update_already_holding_every_value_makes_no_write` red.

## Post-deploy check (sandbox company 5)

Sub-customer create under 100000001, sub-item create under item 21, then a
PATCH of the sub-customer's DisplayName and BillAddr, then the same PATCH again
(expect no SyncToken change).
