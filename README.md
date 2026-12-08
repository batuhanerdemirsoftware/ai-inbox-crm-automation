# AI Inbox → CRM Automation (n8n)

[![CI](https://github.com/batuhanerdemirsoftware/ai-inbox-crm-automation/actions/workflows/ci.yml/badge.svg)](https://github.com/batuhanerdemirsoftware/ai-inbox-crm-automation/actions/workflows/ci.yml)
![n8n 3.5](https://img.shields.io/badge/n8n-3.5.4%20self--hosted-EA4B71)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![mypy strict](https://img.shields.io/badge/mypy-strict-blue)
![coverage gate](https://img.shields.io/badge/coverage%20gate-%E2%89%A580%25-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Customer e-mails in, clean CRM records and approved replies out: n8n classifies each e-mail with an LLM (personal data masked first), upserts the contact, company and deal in HubSpot, and posts a draft reply to Slack where a person approves, edits or rejects it before anything is sent.**

![Demo: a lead e-mail becomes a deal in the CRM and an approval card in Slack; Approve sends the reply and the card updates](docs/portfolio/demo.gif)

## What it does

A sales and support inbox for a fictional lab-equipment supplier, Kestrel Labware (fictional). The main deliverable is **eleven n8n workflows** in [`workflows/`](workflows) that you import into your own n8n; a small Python service does the parts that should not live in a no-code canvas (masking, schema validation, request signing, state).

- **Classify and extract.** Each new e-mail is sorted into lead, support, invoice or spam, and the useful fields are extracted into a strict JSON schema (company, product, quantity, budget, order number, priority). Spam and invoices are decided by rules without the LLM; anything the model is unsure about goes to a person as "needs review".
- **Mask personal data before the LLM.** E-mail addresses, phone numbers, IBANs, card numbers and the sender's name are replaced with placeholders in the subject and body. The model never sees them; they are put back only where the draft needs them.
- **Keep the CRM clean.** Contacts are upserted by e-mail, companies found by domain (free-mail senders get none), deals are created only for leads and keyed by the e-mail's Message-ID, and every e-mail and reply is logged as a note. A second delivery of the same e-mail changes nothing.
- **A person approves every reply in Slack.** The card shows the extracted facts, the draft and anything to double-check (amounts, dates, removed links). Approve sends it, Edit opens a modal with the draft, Reject sends nothing and logs a note. Clicks are verified with Slack's request signature and an approver allow-list.
- **Send at most once.** A send lock is taken before the mail node runs, and the mail nodes themselves never retry; a failure after that point is never retried automatically, it is flagged for a person instead.
- **Failures are handled, not lost.** HTTP nodes retry inside the node; every failed execution lands in a central error workflow that records a dead letter, alerts `#ops-alerts` and re-drives the e-mail with exponential backoff until it succeeds or gives up.
- **Extra workflows:**
  - CRM duplicate clean-up: weekly dry-run report, on-demand merge with a before-image of every record, and one-click undo;
  - spreadsheet intake: a CSV or XLSX contact list is validated row by row (bad e-mails, duplicates, spreadsheet-formula injection, phone length) and only valid rows reach the CRM;
  - daily digest in Slack: e-mails per category, replies sent, approvals waiting, open dead letters.
- **Works offline with no accounts:** Mailpit stands in for the mailbox, a HubSpot-compatible mock CRM and a Slack-compatible mock chat (with a real approval UI) are bundled, and the default LLM is an offline mock. Gmail, HubSpot, Slack and Gemini are one credential switch away ([docs/CUSTOMIZE.md](docs/CUSTOMIZE.md)).

| Approval card in Slack (mock) | The main workflow in n8n |
|---|---|
| ![Approval card](docs/portfolio/01-approval-card.png) | ![n8n workflow](docs/portfolio/02-n8n-workflow.png) |
| **Deals created in the CRM (mock)** | **Ops console: dead letters, dedupe, imports** |
| ![CRM board](docs/portfolio/03-crm-board.png) | ![Ops console](docs/portfolio/04-ops-console.png) |

## Architecture

```mermaid
flowchart LR
    MAIL["Inbox<br/>Mailpit · or Gmail"] --> INTAKE["n8n: Intake<br/>poll · normalise"]
    INTAKE --> PROC["n8n: Process e-mail"]
    PROC -->|"claim by Message-ID"| OPS
    PROC -->|"triage"| OPS["ops API (Python)<br/>rules · PII masking · LLM<br/>strict schema · state"]
    OPS -.->|"masked text only"| LLM["LLM<br/>mock · or Gemini"]
    PROC -->|"upsert contact, company,<br/>deal, notes"| CRM["CRM<br/>HubSpot API · or mock"]
    PROC -->|"approval card"| CHAT["Slack<br/>or mock with desk UI"]
    CHAT -->|"signed click"| OPS
    OPS -->|"resume waiting execution"| PROC
    PROC -->|"send once"| SMTP["Reply<br/>SMTP · or Gmail"]
    PROC -. "any failure" .-> ERR["n8n: Error handler<br/>dead letter · alert · re-drive"]
    ERR --> OPS
```

The workflows are built from [`scripts/build_workflows.py`](scripts/build_workflows.py) (a test fails if the JSON and the script disagree) and imported with the n8n CLI on first start. More diagrams (the approval sequence, failure and re-drive, dedupe with undo, data model, roles) and the design trade-offs are in [ARCHITECTURE.md](ARCHITECTURE.md).

| Workflow | Trigger | What it does |
|---|---|---|
| `01` Intake (Mailpit) | every 10 s | unread mail to the inbox → normalised e-mail → Process e-mail |
| `02` Intake (Gmail) | Gmail trigger | the same for a real Gmail inbox (activate after adding the credential) |
| `10` Process e-mail | sub-workflow | claim → triage → CRM → approval card → wait (72 h max) → send once → log → update card |
| `11` CRM upsert | sub-workflow | contact by e-mail (batch upsert), company by domain, association |
| `20` Open reply editor | webhook | Slack "Edit" → `views.open` modal with the draft |
| `30` Duplicate clean-up | weekly · webhook | paged contact export → plan in ops API → report → merge high-confidence groups |
| `31` Undo clean-up | webhook | re-create merged contacts from their before-image, restore primaries |
| `40` Spreadsheet import | webhook | CSV/XLSX → validate → respond with the report → upsert valid rows |
| `90` Error handler | error trigger | dead letter + Slack alert for any failed execution |
| `91` Re-drive | every minute | dead-lettered e-mails whose backoff elapsed → Process e-mail again |
| `92` Daily digest | 07:00 UTC | yesterday's numbers to `#ops-alerts` |

## Security and reliability decisions

- **The LLM sees masked text only, and its answer is data.** Subject and body are masked together; the e-mail is fenced in the prompt and fence markers inside it are removed. The answer must parse into a schema that forbids unknown fields; an invalid answer is retried once, then the e-mail goes to a person. Reply sentences from the model are filtered: links that are not on exactly the company website (same scheme and host, lookalike domains and bare domains included) are removed, sentences that still contain personal data are dropped, and amounts or dates are flagged for the approver.
- **Nothing is sent without a person.** There is no auto-send path; the only route to the mail node goes through the Wait node, a verified approval and the send lock.
- **Slack clicks are verified like Slack documents it:** HMAC-SHA256 over `v0:timestamp:body` with the signing secret, compared in constant time, 5-minute timestamp window, every signature accepted once (replay table), and only allow-listed user IDs may decide. Each decision is a single conditional update, so a double click or a second approver cannot decide twice.
- **The resume URL never leaves the server side.** The Wait node's resume URL is stored by the ops API and called only on n8n's internal address after a verified decision; the Wait webhook also requires a header token. The ops API refuses to call any other host.
- **Idempotency everywhere it matters:** e-mails are claimed by Message-ID, contacts upserted by e-mail, deals keyed by Message-ID, the inbound note is skipped on a re-drive, and the send lock makes the reply at-most-once.
- **Secrets live in n8n credentials.** No workflow contains a token, URL credential or `$env` lookup (n8n's env access is blocked and Code/Execute Command nodes are disabled); a test checks every exported node. The exception is the Slack signing secret, held by the ops API because the signature must be checked before anything else runs (see [SECURITY.md](SECURITY.md)).
- **Least privilege in PostgreSQL:** n8n, the ops schema owner, the ops app role and each mock have their own role; the app role cannot change the schema, rewrite the LLM call log or the audit log, and no role can read another service's database.
- **Spreadsheet rows are untrusted:** cells starting with `=`, `+`, `-`, `@` are rejected (formula injection), e-mails are validated, duplicates and over-long values are reported, and at most 5,000 rows are read.

## Quick start

Requirements: Docker with Compose v2. No API keys or accounts are needed.

```bash
git clone https://github.com/batuhanerdemirsoftware/ai-inbox-crm-automation.git
cd ai-inbox-crm-automation
cp .env.example .env    # placeholders: fine locally, change them for anything else
docker compose up -d --build --wait
make demo               # send the demo e-mails, seed CRM duplicates, post the demo spreadsheet
```

First start takes about a minute: n8n imports the credentials and the eleven workflows and publishes them (the Gmail intake stays inactive until you add a Gmail credential).

| What | Where | Login |
|---|---|---|
| Approval desk (Slack-compatible mock) | http://localhost:8302 | pick a user in the sidebar |
| n8n editor | http://localhost:5680 | `N8N_OWNER_EMAIL` / `N8N_OWNER_PASSWORD` from `.env` |
| CRM (HubSpot-compatible mock) | http://localhost:8301 | none (read-only view) |
| Ops console | http://localhost:8300 | `admin` / `CONSOLE_PASSWORD` from `.env` |
| Mailpit (inbox and sent replies) | http://localhost:8025 | `mailpit` / `MAILPIT_PASSWORD` from `.env` |

Then open the approval desk: each lead, support request and invoice has a card. Alex Morgan and Sam Rivera are approvers; Jordan Lee is not (a click from Jordan is refused). Approve one and watch the reply arrive in Mailpit and the note appear in the CRM.

### Switching to real Gmail, HubSpot, Slack and Gemini

Each provider is a credential in n8n plus one setting; nothing in the workflows changes. In short: create a HubSpot private app token and replace the "HubSpot (mock CRM)" credential, set `CRM_BASE_URL=https://api.hubapi.com`; create a Slack app with an interactivity URL pointing at the ops API, replace the "Slack (mock chat)" credential and set `CHAT_BASE_URL=https://slack.com/api`, `SLACK_SIGNING_SECRET` and the channel IDs; connect the "Gmail account" credential, activate `02 Intake (Gmail)`, deactivate `01` and set `MAIL_PROVIDER=gmail`; set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY`. The step-by-step version, required scopes and the custom CRM properties are in [docs/CUSTOMIZE.md](docs/CUSTOMIZE.md). Do not send real customer data to a free LLM tier.

## Tests and quality

| Check | Command | What it covers |
|---|---|---|
| Unit + integration | `make test` | 158 tests against a real PostgreSQL 17: masking, rules, triage with a scripted LLM, Slack signing, the ops API, console, DB role limits, both mocks; branch coverage gate 80% |
| End-to-end | `make e2e` | the real n8n with the exported workflows: lead → CRM → card → approve → reply; edit; reject; duplicate delivery; spam; PII; signed/replayed/forbidden clicks; CRM outage → dead letter → re-drive; spreadsheet import; dedupe dry run, merge and undo (11 scenarios) |
| Lint + types | `make lint` | ruff, mypy `--strict`, and the workflow JSON matches its builder |
| Eval | `make eval` | triage on the 21 synthetic e-mails ([eval/report.md](eval/report.md)) |
| Secrets | `make secrets` | gitleaks over the full history (also a pre-commit hook) |
| Dependencies | `make audit` | pip-audit of the locked runtime dependencies |

CI runs all of these plus a compose smoke test on every push ([.github/workflows/ci.yml](.github/workflows/ci.yml)).

**Eval results (offline mock LLM, 21 synthetic e-mails):** category 21/21; personal data found in LLM prompts 0; prompt-injection e-mails that changed the draft or the category 0/2; extracted fields all correct except quantity (5/7: the mock misses "two ultra-low freezers" and "12 pipettes" phrased that way). The labels were written with the fixtures, so these numbers are a regression check, not a claim about real-world accuracy; run `make eval` with `LLM_PROVIDER=gemini` to score a real model on the same set.

## Limitations

- **Synthetic data only.** 21 hand-written e-mails and 8 CRM contacts. Real inboxes have threads, forwards, signatures, HTML-only mail and other languages; none of that is evaluated here.
- **The mocks implement only what the workflows call.** The mock CRM covers the HubSpot v3/v4 endpoints used here (objects, search, batch upsert, merge, default associations) and the mock chat covers `chat.postMessage`, `chat.update`, `views.open` and `conversations.history`. Real HubSpot has rate limits, custom property setup and permission scopes; real Slack needs a public HTTPS interactivity URL.
- **The Gmail path is not exercised by tests.** It uses n8n's own Gmail nodes and is documented, but CI cannot run it without an account.
- **Masking is pattern-based.** Names are masked when they are the sender's or introduced with "my name is"; other people's names in the body and free-text addresses can reach the LLM. Use an LLM with a data-processing agreement for real mail.
- **Mailpit intake marks a message read when it fetches it.** If n8n crashes between fetching and claiming, that e-mail is skipped; the Gmail intake marks as read only after processing started.
- **The approval wait is 72 hours.** After that the card is marked expired and nothing is sent; there is no reminder.
- **One n8n instance.** No queue mode or worker scaling; executions waiting for approval live in n8n's database.
- **Dedupe undo restores records, not history.** A merged contact comes back with its properties and its company and deal links but a new record ID; notes created on it before the merge stay on the primary, and the primary keeps the merged ID in HubSpot's read-only `hs_merged_object_ids`. Undo puts the primary's secondary e-mails back first; on real HubSpot that may need its secondary-e-mail endpoint instead, which is not tested here.
- **Dedupe merges only on strong evidence.** Automatic merges need the same e-mail, or the same phone and last name; a shared phone alone or the same name at a domain is listed for review. A merge whose confirmation step failed is not in the undo log; it is recorded as a dead letter for a person.
- **A card is not updated when sending fails.** The e-mail is marked "needs manual check" and `#ops-alerts` gets the error, but the approval card keeps showing the decision as it was; clicking it again is refused because the approval is already decided.

## Project layout

```
workflows/          the eleven n8n workflows (the deliverable), generated by scripts/build_workflows.py
src/inboxcrm/ops/   ops API: triage (rules, masking, LLM, schema), approvals, dead letters, dedupe, imports, console
src/inboxcrm/crm_mock/, chat_mock/   HubSpot- and Slack-compatible mocks with their UIs
docker/             PostgreSQL roles, n8n bootstrap (owner, credentials, import, publish)
tests/              unit, integration (real PostgreSQL), workflow file checks, e2e harness
eval/               triage evaluation report
capture/            screenshots, demo GIF and cover (headless Chromium in a container)
```

## License

MIT, see [LICENSE](LICENSE). Kestrel Labware and every person, company and address in the data are fictional; all domains end in `.example`.
