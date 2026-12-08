"""Database access for the ops API.

Every state change is a single conditional statement, so concurrent or repeated calls
(n8n retries, double clicks) cannot apply twice.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, and_, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from inboxcrm.ops.tables import (
    approvals,
    audit_log,
    dead_letters,
    dedupe_runs,
    dedupe_undo,
    imports,
    llm_calls,
    messages,
    seen_signatures,
)
from inboxcrm.ops.triage.schema import InboundEmail, TriageResult

FINAL_STATUSES = ("sent", "rejected", "expired", "spam", "needs_manual_check")


def now() -> datetime:
    """Return the current UTC time (one place to read the clock)."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class Claim:
    """Result of claiming an e-mail for processing."""

    claimed: bool
    status: str
    redrive: bool = False
    crm_note_id: str | None = None


class Store:
    """Repository over the ops schema."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # ------------------------------------------------------------------ messages
    def claim(self, email: InboundEmail, execution_id: str | None) -> Claim:
        """Claim an e-mail by Message-ID.

        A duplicate delivery is not claimed again; an e-mail whose last attempt failed is
        (that is how dead letters are re-driven).
        """
        payload = email.model_dump(mode="json")
        with self.engine.begin() as conn:
            row = conn.execute(
                pg_insert(messages)
                .values(
                    message_id=email.message_id,
                    source=email.source,
                    from_email=email.from_email,
                    from_name=email.from_name,
                    subject=email.subject[:500],
                    received_at=email.received_at or now(),
                    payload=payload,
                    execution_id=execution_id,
                )
                .on_conflict_do_nothing(index_elements=["message_id"])
                .returning(messages.c.status)
            ).first()
            if row:
                return Claim(claimed=True, status=row.status)
            retried = conn.execute(
                update(messages)
                .where(messages.c.message_id == email.message_id, messages.c.status == "failed")
                .values(status="claimed", execution_id=execution_id, updated_at=now())
                .returning(messages.c.status, messages.c.crm_note_id)
            ).first()
            if retried:
                # A re-drive skips steps that already happened (the inbound CRM note).
                return Claim(
                    claimed=True, status="claimed", redrive=True, crm_note_id=retried.crm_note_id
                )
            status = conn.execute(
                select(messages.c.status).where(messages.c.message_id == email.message_id)
            ).scalar_one()
            return Claim(claimed=False, status=status)

    def save_triage(self, result: TriageResult) -> None:
        """Store the triage outcome (category, summary, full result for the console)."""
        status = "spam" if result.category == "spam" else "triaged"
        with self.engine.begin() as conn:
            conn.execute(
                update(messages)
                .where(messages.c.message_id == result.message_id)
                .values(
                    status=status,
                    category=result.category,
                    confidence=result.confidence,
                    decided_by=result.decided_by,
                    summary=result.summary,
                    triage=result.model_dump(mode="json"),
                    updated_at=now(),
                )
            )

    def update_message(self, message_id: str, **values: Any) -> bool:
        """Set status and/or CRM ids; resolves the e-mail's dead letter on a final status."""
        allowed = {"status", "crm_contact_id", "crm_company_id", "crm_deal_id", "crm_note_id"}
        values = {k: v for k, v in values.items() if k in allowed and v is not None}
        with self.engine.begin() as conn:
            done = conn.execute(
                update(messages)
                .where(messages.c.message_id == message_id)
                .values(**values, updated_at=now())
                .returning(messages.c.id)
            ).first()
            if done and values.get("status") in FINAL_STATUSES:
                conn.execute(
                    update(dead_letters)
                    .where(
                        dead_letters.c.message_id == message_id,
                        dead_letters.c.status.in_(("pending", "retrying")),
                    )
                    .values(status="resolved", updated_at=now())
                )
        return done is not None

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        """One message row as a dict."""
        with self.engine.connect() as conn:
            row = conn.execute(select(messages).where(messages.c.message_id == message_id)).first()
        return dict(row._mapping) if row else None

    def acquire_send_lock(self, message_id: str) -> bool:
        """At most one send attempt per e-mail, ever (also across re-drives)."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(messages)
                .where(messages.c.message_id == message_id, messages.c.send_locked_at.is_(None))
                .values(send_locked_at=now())
                .returning(messages.c.id)
            ).first()
        return row is not None

    # ------------------------------------------------------------------ LLM audit
    def record_llm_call(self, result: TriageResult, prompt_sha256: str, outcome: str) -> None:
        """Audit one triage LLM call (no prompt text, only its hash and counts)."""
        if result.llm is None:
            return
        with self.engine.begin() as conn:
            conn.execute(
                insert(llm_calls).values(
                    message_id=result.message_id,
                    provider=result.llm.provider,
                    model=result.llm.model or "-",
                    prompt_sha256=prompt_sha256,
                    masked_entities=result.masked_entities,
                    input_tokens=result.llm.input_tokens,
                    output_tokens=result.llm.output_tokens,
                    attempts=result.llm.attempts,
                    outcome=outcome,
                )
            )

    def tokens_used_today(self) -> int:
        """Input + output tokens spent since midnight UTC."""
        midnight = datetime.combine(now().date(), datetime.min.time(), UTC)
        with self.engine.connect() as conn:
            used = conn.execute(
                select(
                    func.coalesce(func.sum(llm_calls.c.input_tokens + llm_calls.c.output_tokens), 0)
                ).where(llm_calls.c.created_at >= midnight)
            ).scalar_one()
        return int(used)

    # ------------------------------------------------------------------ approvals
    def create_approval(self, message_id: str, resume_url: str, subject: str, body: str) -> str:
        """Create a pending approval; one open approval per e-mail (a re-drive replaces it)."""
        approval_id = "apr_" + secrets.token_urlsafe(12)
        with self.engine.begin() as conn:
            conn.execute(
                update(approvals)
                .where(approvals.c.message_id == message_id, approvals.c.status == "pending")
                .values(status="superseded", decided_at=now())
            )
            conn.execute(
                insert(approvals).values(
                    id=approval_id,
                    message_id=message_id,
                    resume_url=resume_url,
                    draft_subject=subject,
                    draft_body=body,
                )
            )
            conn.execute(
                update(messages)
                .where(messages.c.message_id == message_id)
                .values(status="awaiting_approval", updated_at=now())
            )
        return approval_id

    def approval_posted(self, approval_id: str, channel: str, ts: str) -> bool:
        """Remember where the approval card was posted (for later chat.update)."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(approvals)
                .where(approvals.c.id == approval_id)
                .values(channel=channel, chat_ts=ts)
                .returning(approvals.c.id)
            ).first()
        return row is not None

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        """One approval with its message's triage result."""
        with self.engine.connect() as conn:
            row = conn.execute(
                select(approvals, messages.c.triage, messages.c.from_email)
                .join(messages, messages.c.message_id == approvals.c.message_id)
                .where(approvals.c.id == approval_id)
            ).first()
        return dict(row._mapping) if row else None

    def decide(
        self, approval_id: str, status: str, user_id: str, final_body: str | None
    ) -> dict[str, Any] | None:
        """Pending -> approved/edited/rejected/expired, exactly once. None if already decided."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(approvals)
                .where(approvals.c.id == approval_id, approvals.c.status == "pending")
                .values(
                    status=status,
                    decided_by=user_id,
                    decided_at=now(),
                    final_body=final_body,
                )
                .returning(approvals)
            ).first()
        return dict(row._mapping) if row else None

    def reopen(self, approval_id: str) -> None:
        """Undo a decision whose workflow could not be resumed, so it can be clicked again."""
        with self.engine.begin() as conn:
            conn.execute(
                update(approvals)
                .where(approvals.c.id == approval_id, approvals.c.status != "pending")
                .values(status="pending", decided_by=None, decided_at=None, final_body=None)
            )

    def set_outcome(self, approval_id: str, outcome: str) -> dict[str, Any] | None:
        """Record what happened after the decision (sent, rejected, expired, failed)."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(approvals)
                .where(approvals.c.id == approval_id)
                .values(outcome=outcome)
                .returning(approvals)
            ).first()
        return dict(row._mapping) if row else None

    def remember_signature(self, signature: str, max_age: timedelta) -> bool:
        """Remember a signature; False if this exact request was seen before (a replay)."""
        with self.engine.begin() as conn:
            conn.execute(
                seen_signatures.delete().where(seen_signatures.c.seen_at < now() - max_age)
            )
            row = conn.execute(
                pg_insert(seen_signatures)
                .values(signature=signature)
                .on_conflict_do_nothing()
                .returning(seen_signatures.c.signature)
            ).first()
        return row is not None

    # ------------------------------------------------------------------ dead letters
    def record_failure(
        self,
        workflow: str,
        node: str | None,
        error: str,
        execution_id: str | None,
        base_seconds: int,
        max_attempts: int,
    ) -> dict[str, Any]:
        """Record a failed execution.

        If it belongs to an e-mail, mark the e-mail failed and schedule a re-drive with
        exponential backoff; after `max_attempts` give up.
        """
        error = error[:2000]
        with self.engine.begin() as conn:
            msg = None
            if execution_id:
                msg = conn.execute(
                    select(
                        messages.c.message_id, messages.c.send_locked_at, messages.c.status
                    ).where(messages.c.execution_id == execution_id)
                ).first()
            # Not about one e-mail, or about one whose outcome is already final (e.g. only the
            # card update failed): a person looks at it; the e-mail is never re-processed.
            if msg is None or msg.status in FINAL_STATUSES:
                row = conn.execute(
                    insert(dead_letters)
                    .values(
                        workflow=workflow,
                        node=node,
                        error=error,
                        execution_id=execution_id,
                        message_id=msg.message_id if msg else None,
                        status="manual",
                    )
                    .returning(dead_letters)
                ).one()
                return dict(row._mapping)
            conn.execute(
                update(messages)
                .where(messages.c.message_id == msg.message_id)
                .values(status="failed", updated_at=now())
            )
            existing = conn.execute(
                select(dead_letters)
                .where(
                    dead_letters.c.message_id == msg.message_id,
                    dead_letters.c.status.in_(("pending", "retrying")),
                )
                .with_for_update()
            ).first()
            attempts = existing.attempts if existing else 0
            give_up = attempts >= max_attempts or msg.send_locked_at is not None
            values = {
                "workflow": workflow,
                "node": node,
                "error": error,
                "execution_id": execution_id,
                "status": "abandoned" if give_up else "pending",
                "next_attempt_at": None
                if give_up
                else now() + timedelta(seconds=base_seconds * 2**attempts),
                "updated_at": now(),
            }
            if existing:
                row = conn.execute(
                    update(dead_letters)
                    .where(dead_letters.c.id == existing.id)
                    .values(**values)
                    .returning(dead_letters)
                ).one()
            else:
                row = conn.execute(
                    insert(dead_letters)
                    .values(message_id=msg.message_id, **values)
                    .returning(dead_letters)
                ).one()
            if give_up and msg.send_locked_at is not None:
                conn.execute(
                    update(messages)
                    .where(messages.c.message_id == msg.message_id)
                    .values(status="needs_manual_check", updated_at=now())
                )
        return dict(row._mapping)

    def due_redrives(self, limit: int = 20) -> list[dict[str, Any]]:
        """Dead letters whose backoff has elapsed, with the e-mail payload to re-run.

        Each returned row is moved to `retrying` in the same statement, so two concurrent
        schedulers cannot pick up the same e-mail.
        """
        with self.engine.begin() as conn:
            due = (
                select(dead_letters.c.id)
                .where(dead_letters.c.status == "pending", dead_letters.c.next_attempt_at <= now())
                .order_by(dead_letters.c.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            rows = conn.execute(
                update(dead_letters)
                .where(dead_letters.c.id.in_(due))
                .values(status="retrying", attempts=dead_letters.c.attempts + 1, updated_at=now())
                .returning(dead_letters.c.id, dead_letters.c.message_id, dead_letters.c.attempts)
            ).all()
            payloads = dict(
                conn.execute(
                    select(messages.c.message_id, messages.c.payload).where(
                        messages.c.message_id.in_([r.message_id for r in rows])
                    )
                ).all()
            )
            gone = [r.id for r in rows if not payloads.get(r.message_id)]
            if gone:  # the stored e-mail was purged (retention): nothing left to re-run
                conn.execute(
                    update(dead_letters)
                    .where(dead_letters.c.id.in_(gone))
                    .values(status="manual", next_attempt_at=None, updated_at=now())
                )
        return [
            {"id": r.id, "attempt": r.attempts, "email": payloads.get(r.message_id)}
            for r in rows
            if payloads.get(r.message_id)
        ]

    def retry_now(self, dead_letter_id: int) -> bool:
        """Console action: re-drive this dead letter at the next scheduler tick."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(dead_letters)
                .where(
                    dead_letters.c.id == dead_letter_id,
                    dead_letters.c.status.in_(("pending", "abandoned")),
                    dead_letters.c.message_id.in_(
                        # never re-drive an e-mail whose reply may already have gone out
                        select(messages.c.message_id).where(
                            messages.c.send_locked_at.is_(None),
                            messages.c.status.not_in(FINAL_STATUSES),
                        )
                    ),
                )
                .values(status="pending", next_attempt_at=now(), updated_at=now())
                .returning(dead_letters.c.id)
            ).first()
        return row is not None

    def purge_payloads(self, retention_days: int) -> int:
        """Drop stored e-mail bodies older than the retention period (data minimisation)."""
        with self.engine.begin() as conn:
            result = conn.execute(
                update(messages)
                .where(
                    messages.c.payload.is_not(None),
                    messages.c.received_at < now() - timedelta(days=retention_days),
                )
                .values(payload=None)
            )
        return result.rowcount

    # ------------------------------------------------------------------ dedupe
    def create_dedupe_run(
        self,
        mode: str,
        scanned: int,
        groups: list[dict[str, Any]],
        snapshots: dict[str, dict[str, Any]],
    ) -> int:
        """Store a plan and, for an apply run, the before-image of every merge."""
        with self.engine.begin() as conn:
            run_id: int = conn.execute(
                insert(dedupe_runs)
                .values(mode=mode, contacts_scanned=scanned, groups=groups)
                .returning(dedupe_runs.c.id)
            ).scalar_one()
            if mode == "apply":
                for group in groups:
                    if group["confidence"] != "high":
                        continue
                    for merged_id in group["secondary_ids"]:
                        conn.execute(
                            insert(dedupe_undo).values(
                                run_id=run_id,
                                primary_id=group["primary_id"],
                                merged_id=merged_id,
                                primary_before=snapshots[group["primary_id"]],
                                merged_before=snapshots[merged_id],
                            )
                        )
        return run_id

    def mark_merged(self, run_id: int, primary_id: str, merged_id: str) -> bool:
        """Mark the merge of this pair as done."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(dedupe_undo)
                .where(
                    dedupe_undo.c.run_id == run_id,
                    dedupe_undo.c.primary_id == primary_id,
                    dedupe_undo.c.merged_id == merged_id,
                )
                .values(applied=True)
                .returning(dedupe_undo.c.id)
            ).first()
        return row is not None

    def finish_run(self, run_id: int, status: str) -> None:
        """Close a dedupe run (applied, dry_run, undone)."""
        with self.engine.begin() as conn:
            conn.execute(
                update(dedupe_runs)
                .where(dedupe_runs.c.id == run_id)
                .values(status=status, finished_at=now())
            )

    def undo_entries(self, run_id: int) -> list[dict[str, Any]]:
        """List applied, not yet undone merges of a run, newest first."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(dedupe_undo)
                .where(
                    dedupe_undo.c.run_id == run_id,
                    dedupe_undo.c.applied.is_(True),
                    dedupe_undo.c.undone_at.is_(None),
                )
                .order_by(dedupe_undo.c.id.desc())
            ).all()
        return [dict(r._mapping) for r in rows]

    def mark_undone(self, undo_id: int, restored_id: str) -> bool:
        """One merge was reversed; `restored_id` is the re-created contact."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(dedupe_undo)
                .where(dedupe_undo.c.id == undo_id, dedupe_undo.c.undone_at.is_(None))
                .values(undone_at=now(), restored_id=restored_id)
                .returning(dedupe_undo.c.run_id)
            ).first()
        return row is not None

    # ------------------------------------------------------------------ imports
    def create_import(self, filename: str, report: dict[str, Any]) -> int:
        """Store a validation report."""
        with self.engine.begin() as conn:
            import_id: int = conn.execute(
                insert(imports)
                .values(
                    filename=filename[:200],
                    total=report["total"],
                    valid=len(report["valid"]),
                    invalid=len(report["invalid"]),
                    report=report,
                )
                .returning(imports.c.id)
            ).scalar_one()
        return import_id

    def finish_import(self, import_id: int, imported: int, failed: int) -> bool:
        """Record how many valid rows the workflow wrote to the CRM."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(imports)
                .where(imports.c.id == import_id)
                .values(status=f"imported {imported}, failed {failed}")
                .returning(imports.c.id)
            ).first()
        return row is not None

    # ------------------------------------------------------------------ audit + console
    def audit(self, event: str, actor: str | None, subject: str | None, **detail: Any) -> None:
        """Append one audit event."""
        with self.engine.begin() as conn:
            conn.execute(
                insert(audit_log).values(event=event, actor=actor, subject=subject, detail=detail)
            )

    def digest(self, day: date) -> dict[str, Any]:
        """Count one UTC day, for the daily digest and the console header."""
        start = datetime.combine(day, datetime.min.time(), UTC)
        end = start + timedelta(days=1)
        in_day = and_(messages.c.received_at >= start, messages.c.received_at < end)
        with self.engine.connect() as conn:
            by_status: dict[str, int] = dict(
                conn.execute(
                    select(messages.c.status, func.count())
                    .where(in_day)
                    .group_by(messages.c.status)
                ).all()
            )
            by_category: dict[str, int] = dict(
                conn.execute(
                    select(messages.c.category, func.count())
                    .where(in_day, messages.c.category.is_not(None))
                    .group_by(messages.c.category)
                ).all()
            )
            pending = conn.execute(
                select(func.count()).where(approvals.c.status == "pending")
            ).scalar_one()
            open_dead = conn.execute(
                select(func.count()).where(
                    dead_letters.c.status.in_(("pending", "retrying", "abandoned", "manual"))
                )
            ).scalar_one()
            abandoned = conn.execute(
                select(func.count()).where(dead_letters.c.status == "abandoned")
            ).scalar_one()
        return {
            "day": day.isoformat(),
            "received": sum(by_status.values()),
            "by_status": by_status,
            "by_category": by_category,
            "pending_approvals": pending,
            "open_dead_letters": open_dead,
            "abandoned": abandoned,
        }

    def recent_messages(self, limit: int = 50) -> list[dict[str, Any]]:
        """Newest e-mails for the console (no payload)."""
        cols = [c for c in messages.c if c.name not in ("payload", "triage")]
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(*cols, messages.c.triage["confidence"].label("conf"))
                .order_by(messages.c.received_at.desc())
                .limit(limit)
            ).all()
        return [dict(r._mapping) for r in rows]

    def list_rows(self, table: str, limit: int = 100) -> list[dict[str, Any]]:
        """Newest rows of a console table (dead letters, dedupe runs, imports, approvals)."""
        source = {
            "dead_letters": dead_letters,
            "dedupe_runs": dedupe_runs,
            "imports": imports,
            "approvals": approvals,
            "audit_log": audit_log,
        }[table]
        order = source.c.id.desc() if table != "approvals" else source.c.created_at.desc()
        with self.engine.connect() as conn:
            rows = conn.execute(select(source).order_by(order).limit(limit)).all()
        return [dict(r._mapping) for r in rows]

    def get_row(self, table: str, row_id: int) -> dict[str, Any] | None:
        """One dedupe run or import, by id."""
        source = {"dedupe_runs": dedupe_runs, "imports": imports}[table]
        with self.engine.connect() as conn:
            row = conn.execute(select(source).where(source.c.id == row_id)).first()
        return dict(row._mapping) if row else None

    def run_undo_rows(self, run_id: int) -> list[dict[str, Any]]:
        """All undo entries of a run (for the console's run page)."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(dedupe_undo).where(dedupe_undo.c.run_id == run_id).order_by(dedupe_undo.c.id)
            ).all()
        return [dict(r._mapping) for r in rows]

    def open_dead_letter_count(self) -> int:
        """Dead letters that still need attention."""
        with self.engine.connect() as conn:
            return int(
                conn.execute(
                    select(func.count()).where(
                        or_(
                            dead_letters.c.status.in_(("pending", "retrying", "abandoned")),
                            dead_letters.c.status == "manual",
                        )
                    )
                ).scalar_one()
            )
