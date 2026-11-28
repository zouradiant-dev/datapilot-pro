# Public subscription cash fixture

`invoices.csv` is the unmodified invoice table of *Subscription E-Commerce Churn and Recurring Billing History* v1. The publisher generated this synthetic dataset and released it under CC0 1.0. The invoice file contains 987 rows and uses CRLF line endings. [Source, schema, download and SHA-256](https://databasesample.com/datasets/subscription-e-commerce-churn-and-recurring-billing-history)

SHA-256: `c7b082b97cd81ce2fcc69552572e7cb2580131de90d681f1ae3101ee915c343a`.

The publisher identifies the plan price as USD. Each invoice has the locked price of its subscription in major units. There are 865 invoices with final status `paid`, 75 `failed` and 47 `refunded`. For collections, count a settled charge on `paid_at` even if its final status became `refunded`. Calendar dates follow the source timestamps as written. The file specifies no UTC offset.

The file records a refund timestamp and the charge amount but has no separate refund amount. The following refund totals use the **fixture-only assumption of one full refund per refunded invoice**. A production report requires either a reviewed full-refund policy applicable to that source or an explicit monetary refund field. The default explicit-amount policy reports the refund metric as unavailable on this file.

An independent pass over the original CSV using decimal arithmetic gives these acceptance values. The date windows are half-open calendar months.

| Window | Collections USD | Full-refund scenario USD | Refunds of prior-month charges | Prior-month amount USD |
| --- | ---: | ---: | ---: | ---: |
| October 2024 | 1,121.54 | 97.07 | 2 (invoice IDs 524 and 556) | 63.16 |
| February 2025 | 1,126.12 | 109.44 | 2 (invoice IDs 156 and 649) | 109.44 |
| All 987 rows | 33,665.73 | 1,626.40 | 18 | 601.70 |

Selecting October 2024 collections using only the final `paid` status gives 1,087.63 USD and omits a 33.91 USD payment subsequently refunded. September-origin refunds count in October refund totals, independently of October collections.

## Mixed-currency example

`mixed_invoices.csv` is a separate five-row fixture authored for the USD/CNY tests. The original public invoice CSV has no per-row currency or refund amount. The mixed example explicitly records both.

| Month | USD collections | USD refunds | CNY collections | CNY refunds |
| --- | ---: | ---: | ---: | ---: |
| October 2024 | 100.00 | 20.00 | 500.00 | 50.00 |
| November 2024 | 0.00 | 10.00 | 0.00 | 0.00 |

For October, the two USD charges are 60.25 and 39.75. A September charge produces the 20.00 USD refund on October 1; the partial refund on the 39.75 charge belongs to November 1. The failed CNY charge of 999.00 contributes nothing. The synthetic source covers September through November 2024.
