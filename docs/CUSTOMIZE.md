# Customizing and switching to real providers

Everything provider-specific is either an **n8n credential** (secrets) or a **setting in `.env`** that the ops API hands to the workflows (non-secret: base URLs, channel IDs, the mail provider). The workflows themselves stay the same.

After changing `.env`, run `docker compose up -d` (the ops API reads the settings on start). Credentials are changed in the n8n editor (http://localhost:5680 → Credentials); keep `N8N_BOOTSTRAP=first-run` so your edited credentials are not overwritten.

## HubSpot instead of the mock CRM

1. In HubSpot: Settings → Integrations → Private apps → create an app with the scopes `crm.objects.contacts.read/write`, `crm.objects.companies.read/write`, `crm.objects.deals.read/write` (notes are written through the contacts scope).
2. Create one custom deal property: internal name `inbox_message_id`, single-line text, "unique value" on. Deals are looked up by it, so a re-processed e-mail never creates a second deal.
3. In n8n: open the credential **HubSpot (mock CRM)**, paste the app's access token, rename it if you like (the workflows reference it by ID).
4. In `.env`: `CRM_BASE_URL=https://api.hubapi.com`.

The association type IDs used (contact→company 279, deal→contact 3, deal→company 341, note→contact 202, note→deal 214, contact→deal 4) are HubSpot's defaults. Check HubSpot's rate limits for your plan if you import large spreadsheets: the import upserts one row per call.

## Slack instead of the mock chat

1. Create a Slack app (api.slack.com/apps). Bot token scopes: `chat:write`, plus `channels:history` only if you want to run the e2e tests against it.
2. Interactivity & Shortcuts → on → Request URL: `https://<your-host>/slack/interactions` (the ops API; it must be reachable over HTTPS, see SECURITY.md).
3. Install the app, invite it to an approvals channel and an alerts channel.
4. In n8n: open the credential **Slack (mock chat)** and paste the bot token (`xoxb-…`).
5. In `.env`:
   - `CHAT_BASE_URL=https://slack.com/api`
   - `SLACK_SIGNING_SECRET=` the app's Signing Secret (Basic Information)
   - `APPROVAL_CHANNEL=` and `ALERTS_CHANNEL=` the channel IDs (`C…`)
   - `SLACK_APPROVER_IDS=` comma-separated member IDs (`U…`) who may approve

## Gmail instead of Mailpit

1. In Google Cloud: create an OAuth client (Web application) with the redirect URL n8n shows in the Gmail credential dialog; enable the Gmail API.
2. In n8n: open the credential **Gmail account (not connected)**, fill in client ID and secret, and connect the account (scope `gmail.modify`).
3. Activate **Inbox · Intake (Gmail)** and deactivate **Inbox · Intake (Mailpit, offline demo)**.
4. In `.env`: `MAIL_PROVIDER=gmail`. Replies are then sent as replies in the Gmail thread; the SMTP branch is skipped.

To keep Mailpit for intake but send through another SMTP server, edit the **Outbound SMTP (Mailpit)** credential instead and leave `MAIL_PROVIDER=smtp`.

## Gemini instead of the offline mock LLM

In `.env`: `LLM_PROVIDER=gemini`, `GEMINI_API_KEY=` (Google AI Studio), optionally `GEMINI_MODEL`. The key is sent in a header only. `LLM_DAILY_TOKEN_BUDGET` caps daily use; when it is reached, e-mails go to a person as "needs review". Free tiers may use submitted data for training: do not send real customer e-mail to them.

## Changing the business logic

| You want to… | Change |
|---|---|
| new categories or extracted fields | `src/inboxcrm/ops/triage/schema.py` (`LlmTriage`), the prompt in `prompt.py`, the CRM mapping in `pipeline.py` |
| different spam or invoice rules | `src/inboxcrm/ops/triage/rules.py` |
| the reply wording or signature | `src/inboxcrm/ops/triage/drafts.py` |
| the approval card layout | `src/inboxcrm/ops/slack.py` (Block Kit) |
| who may approve | `SLACK_APPROVER_IDS` |
| how long a card waits | `resumeAmount` of the Wait node (workflow `10`) |
| retry timing | `RETRY` in `scripts/build_workflows.py` (inside nodes), `REDRIVE_BASE_SECONDS` / `REDRIVE_MAX_ATTEMPTS` (re-drives) |
| dedupe matching | `src/inboxcrm/ops/dedupe.py` |
| spreadsheet columns | `ALIASES` in `src/inboxcrm/ops/csv_intake.py` |

## Editing the workflows

Two ways, pick one per project:

- **In the n8n editor** (what most teams do): set `N8N_BOOTSTRAP=never` so your changes are not overwritten on restart, edit, and export with `docker compose exec n8n n8n export:workflow --all --separate --output=/tmp/out` when you want them in git. The `tests/workflows` checks then tell you if a change broke a convention (missing retry, inline secret, a reference to a renamed node).
- **In code:** edit `scripts/build_workflows.py`, run `make workflows`, and re-import with `N8N_BOOTSTRAP=always`.

The workflows call the ops API at `http://ops:8000`, the compose service name. If you run the ops API elsewhere, replace that base URL in the HTTP Request nodes (or `OPS` in the builder).
