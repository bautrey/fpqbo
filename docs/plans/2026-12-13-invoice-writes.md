# Invoice writes (fpqbo#113 batch A)

PartnerConnect still creates, sends and voids invoices through Make: scenario 564801 creates them (modules 37 and 80), and 564800 downloads the PDF (module 11) and marks the invoice sent (module 46, a sparse update to `EmailStatus=EmailSent`). The Billing Corrections brief adds invoice void. fpqbo can read and delete invoices, and that is all.

## Endpoints

| Method | Path | Replaces |
|---|---|---|
| POST | `/api/invoices/` | 564801 modules 37, 80 |
| PATCH | `/api/invoices/{id}` `{"EmailStatus": ...}` | 564800 module 46 |
| GET | `/api/invoices/{id}/pdf` | 564800 module 11 |
| POST | `/api/invoices/{id}/void` | Billing Corrections |

## Decisions

- **Create sends a plain dict, never an SDK `Invoice()`.** `Invoice()` starts with `TotalAmt ""`, `GlobalTaxCalculation "TaxExcluded"`, `ExchangeRate 1`, `AllowIPNPayment true`, `EmailStatus "NotSet"`, and empty dates, and `to_json` sends every one of them. The #112 lesson: send only what the caller gave. The answer goes through `_save_new`, so a lost answer is `QboWriteUnconfirmed`, never a 500 that invites a duplicate.
- **Create accepts a closed field list** and refuses unknown keys with 400, as payment create does. The list covers every field Make sets, plus `DocNumber`, `PrivateNote`, `ClassRef`, `DepartmentRef`, `CurrencyRef`, `ExchangeRate`, `GlobalTaxCalculation` and `EmailStatus`. Lines are `SalesItemLineDetail` or `DescriptionOnly`, checked for shape before anything is sent. `Id` and `SyncToken` are refused.
- **The PATCH reuses `_set_field`**, the way the vendor `Vendor1099` PATCH (#114) does. `EmailStatus` is the only patchable field for now, and its value must be `NotSet`, `NeedToSend` or `EmailSent`. A repeat is a no-op.
- **The PDF** is the SDK's `download_pdf`, returned as `application/pdf` bytes. It retries, because it is a read.
- **The void** follows `void_payment`: it fires once with no retry, and only the first fetch maps a 610 to 404. A voided invoice keeps its lines at zero (FOR-138 invoice 81272: TotalAmt 0, Balance 0, 3 lines all 0, PrivateNote "Voided"). So an invoice counts as already voided when TotalAmt is 0, every line amount is 0 and PrivateNote starts with "Voided". The prefix rule gets checked against a sandbox void after deploy.

## Verification

Unit tests prove each one red first. After deploy, on sandbox company 5: create an invoice with Make's 564801 body shape, read it back, PATCH EmailStatus, download the PDF and check that it starts with `%PDF`, then void it twice and expect `already_voided` on the second call.
