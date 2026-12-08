"""The ops schema (owned by `ops_owner`, used by `ops_app`). Grants live in the migration."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA = "ops"
metadata = MetaData(schema=SCHEMA)

# One row per inbound e-mail; `message_id` (the e-mail's Message-ID) is the idempotency key.
messages = Table(
    "messages",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("message_id", Text, nullable=False, unique=True),
    Column("source", Text, nullable=False),
    Column("from_email", Text, nullable=False),
    Column("from_name", Text, nullable=False, server_default=""),
    Column("subject", Text, nullable=False, server_default=""),
    Column("received_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Kept only so a failed e-mail can be re-driven; purged after PAYLOAD_RETENTION_DAYS.
    Column("payload", JSONB),
    Column("status", Text, nullable=False, server_default="claimed"),
    Column("category", Text),
    Column("confidence", Float),
    Column("decided_by", Text),
    Column("summary", Text),
    Column("triage", JSONB),
    Column("crm_contact_id", Text),
    Column("crm_company_id", Text),
    Column("crm_deal_id", Text),
    Column("crm_note_id", Text),
    Column("execution_id", Text),
    Column("send_locked_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

approvals = Table(
    "approvals",
    metadata,
    Column("id", Text, primary_key=True),
    Column("message_id", Text, ForeignKey("ops.messages.message_id"), nullable=False),
    Column("resume_url", Text, nullable=False),
    Column("channel", Text),
    Column("chat_ts", Text),
    Column("draft_subject", Text, nullable=False),
    Column("draft_body", Text, nullable=False),
    Column("final_body", Text),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("outcome", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Slack request signatures already seen (replay protection within the time window).
seen_signatures = Table(
    "seen_signatures",
    metadata,
    Column("signature", Text, primary_key=True),
    Column("seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

dead_letters = Table(
    "dead_letters",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("workflow", Text, nullable=False),
    Column("node", Text),
    Column("error", Text, nullable=False),
    Column("execution_id", Text),
    Column("message_id", Text),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("next_attempt_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

dedupe_runs = Table(
    "dedupe_runs",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("mode", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="planned"),
    Column("contacts_scanned", Integer, nullable=False),
    Column("groups", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
)

# Before-images of every merged record, so a merge run can be undone.
dedupe_undo = Table(
    "dedupe_undo",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("run_id", BigInteger, ForeignKey("ops.dedupe_runs.id"), nullable=False),
    Column("primary_id", Text, nullable=False),
    Column("merged_id", Text, nullable=False),
    Column("primary_before", JSONB, nullable=False),
    Column("merged_before", JSONB, nullable=False),
    Column("applied", Boolean, nullable=False, server_default="false"),
    Column("restored_id", Text),
    Column("undone_at", DateTime(timezone=True)),
)

imports = Table(
    "imports",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("filename", Text, nullable=False),
    Column("total", Integer, nullable=False),
    Column("valid", Integer, nullable=False),
    Column("invalid", Integer, nullable=False),
    Column("report", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default="validated"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Audit of every LLM call: metadata and a hash of the masked prompt, never the text.
llm_calls = Table(
    "llm_calls",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("message_id", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("prompt_sha256", Text, nullable=False),
    Column("masked_entities", Integer, nullable=False),
    Column("input_tokens", Integer, nullable=False),
    Column("output_tokens", Integer, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Append-only trail of decisions and security events (who approved what, rejected requests).
audit_log = Table(
    "audit_log",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("event", Text, nullable=False),
    Column("actor", Text),
    Column("subject", Text),
    Column("detail", JSONB, nullable=False, server_default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
