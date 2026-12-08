"""Ops schema: messages, approvals, dead letters, dedupe runs, imports, LLM and audit logs.

Revision ID: 0001
Revises:
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

from inboxcrm.ops.tables import SCHEMA, metadata

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

APP_ROLE = "ops_app"
# Least privilege for the running service: no DDL, no DELETE except where it is needed;
# the audit and LLM-call logs are append-only.
GRANTS = {
    "messages": "SELECT, INSERT, UPDATE",
    "approvals": "SELECT, INSERT, UPDATE",
    "seen_signatures": "SELECT, INSERT, DELETE",
    "dead_letters": "SELECT, INSERT, UPDATE",
    "dedupe_runs": "SELECT, INSERT, UPDATE",
    "dedupe_undo": "SELECT, INSERT, UPDATE",
    "imports": "SELECT, INSERT, UPDATE",
    "llm_calls": "SELECT, INSERT",
    "audit_log": "SELECT, INSERT",
}


def upgrade() -> None:
    bind = op.get_bind()
    metadata.create_all(bind)
    for table, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON {SCHEMA}.{table} TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {SCHEMA} TO {APP_ROLE}")


def downgrade() -> None:
    metadata.drop_all(op.get_bind())
