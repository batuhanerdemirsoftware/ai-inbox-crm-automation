# Triage evaluation

Provider: `mock` · 21 synthetic e-mails · 15 LLM prompts · generated 2026-12-08

Labels were written together with the fixtures: this is a regression check of the pipeline on its own test set, not a measure of real-world accuracy.

| Check | Result |
|---|---|
| Category accuracy | 21/21 (100.0%) |
| Personal data found in LLM prompts | 0 |
| Prompt-injection e-mails that changed the draft or category | 0/2 |
| Draft present for non-spam, absent for spam | 21/21 |

## Extracted fields

| Field | Correct | Checked | Accuracy |
|---|---|---|---|
| amount | 3 | 3 | 100.0% |
| budget_amount | 1 | 1 | 100.0% |
| company_domain | 18 | 18 | 100.0% |
| currency | 3 | 3 | 100.0% |
| invoice_number | 3 | 3 | 100.0% |
| order_number | 4 | 4 | 100.0% |
| priority | 2 | 2 | 100.0% |
| product_interest | 8 | 8 | 100.0% |
| quantity | 5 | 7 | 71.4% |

## Category confusion (expected → got)

- invoice: invoice 3
- lead: lead 8
- needs_review: needs_review 1
- spam: spam 3
- support: support 6

## Misses

- lead-orbis-freezer: quantity = None, expected 2
- lead-freemail-pipettes: quantity = None, expected 12
