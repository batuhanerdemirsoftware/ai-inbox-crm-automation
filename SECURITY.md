# Security

This is a portfolio project with synthetic data. The controls below are real and tested, but the deployment is a local demo: read "Known gaps" before using it with real mail.

## Reporting a vulnerability

Please open a private security advisory on the GitHub repository (Security → Report a vulnerability) instead of a public issue.

## Threat model

| Asset | Threat | Control | Tested in |
|---|---|---|---|
| Customer personal data | sent to a third-party LLM | subject and body masked (e-mail, phone, IBAN, Luhn-valid card, sender's name, self-introduced names) before the call; only a SHA-256 of the prompt is stored | `tests/unit/test_masking.py`, `test_triage.py`, eval "personal data in prompts" = 0 |
| Reply content | prompt injection in the e-mail makes the draft promise refunds, add links or leak data | e-mail fenced as data, fence markers stripped; strict schema (unknown fields rejected); model sentences filtered: links not on exactly the company's scheme and host removed (lookalike and bare domains too), the "write it yourself" placeholder can never be approved, sentences with personal data dropped, amounts/dates flagged; a person approves every reply | `test_triage.py`, eval injection 0/2, e2e |
| Outgoing mail | sent twice (retry, re-drive, double click) | send lock acquired once per Message-ID before the mail node; mail nodes have no in-node retry; a failure after the lock or after a final outcome is never re-driven; decisions are single conditional updates; a resume that may already have reached n8n is not reopened | `test_ops_api.py`, `test_ops_logic.py`, `tests/workflows/` (no retry on send nodes), e2e duplicate delivery |
| Approval decision | forged or replayed Slack request; non-approver clicks | Slack v0 HMAC-SHA256 over the raw body, constant-time compare, 5-minute window, signature replay table, approver allow-list, audit log of refusals | `test_slack.py`, `test_ops_api.py`, e2e |
| Waiting executions | attacker resumes a Wait node directly | resume URL stored server-side only, never in Slack; Wait webhook requires a header token; the ops API calls only `http://n8n:5678/webhook-waiting/…` (no `..`, no `@`) | `test_ops_logic.py`, `test_ops_api.py` |
| CRM data | duplicates and corrupt records from retries or bad spreadsheets | upsert by e-mail, deals keyed by Message-ID; spreadsheet rows validated (e-mail, duplicates, formula injection, length, phone) before any write; dedupe stores before-images and can undo | `test_ops_logic.py`, `test_mocks.py`, e2e |
| Credentials | tokens in workflow JSON or logs | all provider secrets are n8n credentials (encrypted with `N8N_ENCRYPTION_KEY`); test asserts no node holds an inline token, password or `$env` lookup; the bootstrap unsets tokens before `n8n start`; logs redact keys, passwords and URL credentials | `tests/workflows/`, `test_misc.py` |
| n8n itself | a workflow editor runs code on the host | Code, Execute Command, SSH and local file nodes disabled (`NODES_EXCLUDE`); env access blocked in expressions; editor bound to 127.0.0.1; owner account from env with a bcrypt hash | `docker-compose.yml` (reviewed, not tested automatically) |
| Databases | one compromised service reads or alters another's data | one role per service; the ops app role cannot alter the schema or rewrite `llm_calls` / `audit_log`; no cross-database access; the database network is internal | `test_console_and_db.py` |
| Ops console | password guessing, CSRF | constant-time login check, 5 failures per 5 minutes per client, per-session CSRF token on every form, `SameSite=Strict` session cookie, strict CSP (no inline scripts or styles) | `test_console_and_db.py` |

## Exceptions to "secrets only in n8n credentials"

- `SLACK_SIGNING_SECRET` is read by the ops API (it verifies the signature before anything else runs) and by the mock chat (it signs the desk's clicks).
- `OPS_API_TOKEN` and `N8N_WEBHOOK_TOKEN` are in `.env` because the bootstrap writes them into the n8n credentials on first start; the ops API also needs them to accept n8n's calls and to call n8n's webhooks.

## Known gaps (accepted for a demo, required for production)

- **TLS and a public interactivity URL.** Real Slack needs HTTPS on the ops API's `/slack/interactions`; put it behind a reverse proxy with TLS and expose only that path.
- **Masking is pattern-based** (see README Limitations). Use an LLM under a data-processing agreement, or keep `LLM_PROVIDER=mock`, for real mail.
- **Console login is a single shared account** from `.env`, without 2FA. The login throttle is in memory and per process.
- **n8n's own security posture** (user management, SSO, audit) is n8n's community edition defaults apart from the hardening above.
- **The capture image** (Playwright, used only to make screenshots) pins exact versions but is not hash-locked or covered by pip-audit.
- **Gmail OAuth scopes** are whatever you grant the Gmail credential; `gmail.modify` is enough for this flow.
