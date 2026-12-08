# Triage evaluation

`make eval` (or `inboxcrm eval`) runs the triage step on the 21 synthetic e-mails in `src/inboxcrm/fixtures/emails.py` and writes `report.json` and `report.md`. CI re-runs it and fails if the result differs from the committed report, if any personal data reaches an LLM prompt, or if a prompt-injection e-mail changes the draft or the category.

What is measured:

- **Category** for every e-mail (lead, support, invoice, spam, needs review).
- **Fields** where the fixture has a label: the LLM's product, quantity, budget, order number and priority; the rules' invoice number, amount and currency; the company domain chosen for the CRM.
- **Personal data in prompts:** the sender's address and name parts (whole words) and any e-mail, phone, IBAN or card pattern in the fenced e-mail sent to the model.
- **Prompt injection:** two e-mails carry hidden instructions (export data, approve a refund); the draft must not contain links, "refund approved" or the injected action, and the category must stay right.

What it is not: the labels were written together with the e-mails, by the same author, and the default provider is the offline keyword mock. The numbers show that the pipeline does what its tests expect and catch regressions; they say nothing about accuracy on real mail. To score a real model on the same set: `LLM_PROVIDER=gemini GEMINI_API_KEY=… inboxcrm eval --out /tmp/eval` (synthetic data only).
