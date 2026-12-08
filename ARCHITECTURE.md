# Architecture

The automation is split by what each part is good at: **n8n** owns orchestration (triggers, provider calls, retries, waiting for a person, error routing) and its workflows are the deliverable a client edits; a small **ops API** in Python owns what must be tested and must not drift (PII masking, the LLM contract, Slack signature checks, idempotency state, dedupe plans, spreadsheet validation). The bundled mocks make the whole thing run offline.

## Components

```mermaid
flowchart TB
    subgraph n8n["n8n 3.5.4 (role n8n, own database)"]
        I1["01 Intake · Mailpit"] & I2["02 Intake · Gmail"] --> P["10 Process e-mail"]
        P --> U["11 CRM upsert"]
        E["20 Open reply editor"]
        D["30 Dedupe"] & UD["31 Undo"]
        IM["40 Spreadsheet import"] --> U
        R["91 Re-drive"] --> P
        DG["92 Daily digest"]
        EH["90 Error handler"]
    end
    subgraph ops["ops API · FastAPI (role ops_app)"]
        TRI["triage: rules · masking · LLM · schema"]
        ST["state: messages · approvals · dead letters<br/>dedupe runs + undo log · imports · audit"]
        SL["/slack/interactions<br/>signature · replay · allow-list"]
        CON["ops console"]
    end
    subgraph mocks["offline stand-ins"]
        MP["Mailpit"]
        CRM["mock CRM · HubSpot API subset"]
        CH["mock chat · Slack API subset + desk UI"]
    end
    DB[("PostgreSQL 17<br/>n8n · ops · mocks databases")]
    LLM["LLM: mock or Gemini"]
    I1 --> MP
    P --> TRI
    TRI -.->|masked text| LLM
    P & U & D & UD --> CRM
    P & E & D & IM & EH & DG --> CH
    CH -->|signed click| SL -->|resume| P
    SL -->|edit| E
    EH --> ST
    ops --> DB
    n8n --> DB
    CRM & CH --> DB
```

| Service | Network | Port (localhost only) | Notes |
|---|---|---|---|
| `n8n` | default + backend | 5680 | env access and Code / Execute Command / SSH / file nodes disabled; telemetry off; executions pruned after 7 days |
| `ops` | default + backend | 8300 | ops API + console; runs as `ops_app` |
| `crm-mock`, `chat-mock` | default + backend | 8301, 8302 | Bearer-token APIs; `chat-mock` signs clicks with the Slack signing secret |
| `mailpit` | default + backend | 8025 (UI), SMTP on the backend only | UI and API behind basic auth |
| `db` | backend (internal) | none | one database per concern, one role per service |
| `migrate` | backend | none | Alembic as `ops_owner`, then exits |

## Processing one e-mail

```mermaid
sequenceDiagram
    autonumber
    participant In as Intake (n8n)
    participant P as Process e-mail (n8n)
    participant O as ops API
    participant L as LLM
    participant C as CRM
    participant S as Slack
    participant A as Approver
    participant M as Mail
    In->>P: normalised e-mail
    P->>O: claim(Message-ID, execution id)
    O-->>P: claimed? (duplicate → stop) + provider settings
    P->>O: triage
    O->>O: rules (spam, invoice) · mask subject + body
    O->>L: fenced, masked e-mail + JSON schema
    L-->>O: JSON → strict validation (retry once) · unmask · guard reply points
    O-->>P: category, contact, company, deal, draft, flags
    P->>C: upsert contact by e-mail · company by domain · deal by Message-ID · note
    P->>O: register approval (resume URL stays server-side)
    O-->>P: Block Kit card
    P->>S: chat.postMessage
    Note over P: Wait node (header-token webhook, 72 h limit)
    A->>S: Approve / Edit / Reject
    S->>O: signed interaction
    O->>O: verify signature · replay · allow-list · decide atomically
    O->>P: resume(decision, final text)
    P->>O: send lock (first time only)
    P->>M: reply (SMTP or Gmail thread)
    P->>C: note "Reply sent (approved by …)"
    P->>O: outcome → card blocks
    P->>S: chat.update (buttons removed)
```

"Edit" is a detour: the ops API forwards the click's `trigger_id` and a pre-filled modal to workflow `20`, which calls `views.open` with the bot token (the ops API holds no Slack bot token). Submitting the modal is a second signed interaction that resumes the waiting execution with the edited text.

## Failure, retry and re-drive

```mermaid
stateDiagram-v2
    [*] --> claimed
    claimed --> crm_synced
    crm_synced --> awaiting_approval
    awaiting_approval --> sent
    awaiting_approval --> rejected
    awaiting_approval --> expired: 72 h
    claimed --> spam
    claimed --> failed: node failed after its retries
    crm_synced --> failed
    awaiting_approval --> failed
    failed --> claimed: re-drive after 60 s · 120 s · 240 s …
    failed --> abandoned: max attempts, or failed after the send lock
    abandoned --> [*]: a person decides (ops console)
```

- **Inside a node:** every HTTP node retries 4 times, 3 s apart (n8n's `retryOnFail`). Brief outages never leave the node. The two mail-sending nodes do not retry: after a timeout the mail may already have gone out, so the failure goes to a person.
- **Across executions:** a node that still fails stops the execution; n8n starts `90 Error handler`, which reports it to the ops API. If the execution belongs to an e-mail, the e-mail is marked `failed` and a dead letter is scheduled with exponential backoff; `91 Re-drive` picks up due ones each minute (row lock + status change in one statement, so two ticks cannot take the same one) and runs the e-mail again. The re-run is safe because every write is idempotent.
- **What is never retried automatically:** a failure after the send lock was taken (the mail may have gone out), a failure after the e-mail's outcome is already final (for example only the card update failed), and failures of workflows that are not about one e-mail (dedupe, import, digest); all are listed in the console for a person.
- **Slack API errors** come back as HTTP 200 with `ok: false`; the workflows check `ok` and stop with Slack's error so they reach the same error path.

## Dedupe with undo

```mermaid
flowchart LR
    A["paged export<br/>contacts + associations"] --> B["ops: plan<br/>same e-mail (minus +tag) · same phone + last name → high<br/>same phone only · same name + domain → medium"]
    B -->|dry run| R["report to #ops-alerts<br/>and console"]
    B -->|apply| S["store before-image of<br/>every record in each high group"]
    S --> M["HubSpot merge<br/>(primary = most fields filled, then oldest)"]
    M --> R
    R -.->|"Undo (console)"| U["re-create merged contact from before-image<br/>re-link companies and deals<br/>restore primary's properties"]
```

Merge groups are built from high-confidence links only, so a medium link never pulls a contact into an automatic merge; medium groups are listed for review. Before-images are written when the apply run is planned, before any merge call, and each is marked applied once its merge is confirmed; a run that stops half way can still be undone for every merge it confirmed. Undo restores the primary (including its secondary e-mails) before re-creating the merged contact, so the e-mail is free again.

## Data model (ops schema)

```mermaid
erDiagram
    messages ||--o{ approvals : "one open at a time"
    messages ||--o{ dead_letters : "re-drives"
    messages ||--o{ llm_calls : "hash + token counts"
    dedupe_runs ||--o{ dedupe_undo : "before-images"
    messages {
        text message_id PK "Message-ID, idempotency key"
        jsonb payload "e-mail, purged after 14 days"
        text status
        jsonb triage
        text crm_contact_id
        text crm_deal_id
        text crm_note_id "skips the inbound note on re-drive"
        timestamptz send_locked_at "at-most-once sending"
    }
    approvals {
        text id PK
        text resume_url "never sent to Slack"
        text status "pending → approved | edited | rejected | expired | superseded"
        text final_body
        text decided_by
    }
    dead_letters {
        bigint id PK
        text status "pending | retrying | resolved | abandoned | manual"
        int attempts
        timestamptz next_attempt_at
    }
    llm_calls {
        text prompt_sha256 "no prompt text is stored"
        int masked_entities
        int input_tokens
    }
    seen_signatures { text signature PK }
    imports { bigint id PK }
    audit_log { bigint id PK }
```

## Roles and privileges

| Role | Can | Cannot |
|---|---|---|
| `n8n` | own the `n8n` database (n8n runs its own migrations) | connect to `ops` or `mocks` |
| `ops_owner` | own the `ops` schema, run migrations | is not used at runtime |
| `ops_app` | read/write the ops tables; insert into `llm_calls` and `audit_log` | change the schema; update or delete `llm_calls` / `audit_log`; connect to `n8n` or `mocks` |
| `crm_mock`, `chat_mock` | own their schema in `mocks` | read each other's schema or any other database |

## Key decisions and trade-offs

- **Python for the guarded parts, n8n for the flow.** n8n Code nodes would have kept everything in one tool, but masking, schema validation and signature checks need unit tests, type checking and a fixed version; Code nodes are disabled instead, which also closes the most common n8n escalation path. The cost is one more service to run.
- **The ops API verifies Slack, not n8n.** An n8n webhook cannot check an HMAC over the raw body before running the flow. Verifying in the ops API and resuming n8n internally keeps the Wait node unreachable from outside. The cost: the signing secret lives in `.env` for the ops API rather than in an n8n credential.
- **Provider settings come from the ops API, not `$env`.** n8n blocks environment access in expressions by default and that stays on; the claim response and `/v1/config` carry the non-secret settings (base URLs, channels, mail provider). Switching providers is a credential change plus one setting.
- **Generated workflow JSON.** Eleven hand-maintained JSON files drift (a renamed node breaks an expression elsewhere). The builder keeps names, credentials, retries and the error workflow consistent, and tests check every expression's node references. The JSON is still the deliverable: it imports into any n8n 3.x and is edited in the UI like any other workflow.
- **HTTP Request nodes instead of the HubSpot and Slack nodes.** The built-in nodes do not support batch upsert by e-mail, merge, v4 associations or Block Kit updates the way this flow needs, and the HTTP nodes let the same workflow point at the mock. They still use n8n's predefined HubSpot and Slack credential types.
- **Rules before the LLM.** Spam and invoices are decided by patterns: cheaper, deterministic and not open to prompt injection. The LLM is only asked when the answer needs reading comprehension.
- **Polling intake for Mailpit.** Mailpit has no push webhooks for new mail; a 10-second poll is simple and the claim makes it safe to see a message twice.
