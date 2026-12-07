"""Ticket proposals and explicit confirmation.

A proposal is immutable: changing the text creates a new proposal and marks
the previous one as superseded. Confirmation must name the proposal id and
its content hash and carries a client idempotency key. The domain API is
called with Idempotency-Key = "proposal:<id>", so one proposal can produce
at most one ticket regardless of how many times it is confirmed.
"""
import time
import uuid

from .config import stable_hash
from .domain_client import DomainClient, DomainError, OutcomeUnknown


class ConfirmError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


def proposal_out(r) -> dict:
    return {"proposal_id": str(r["id"]), "status": r["status"], "content_hash": r["content_hash"],
            "payload": r["payload"], "ticket_id": r["ticket_id"],
            "superseded_by": str(r["superseded_by"]) if r["superseded_by"] else None,
            "conversation_id": str(r["conversation_id"]), "created_at": r["created_at"].isoformat()}


class Proposals:
    def __init__(self, pool, domain: DomainClient):
        self.pool = pool
        self.domain = domain

    async def create(self, ctx, payload: dict) -> dict:
        pid = uuid.uuid4()
        h = stable_hash({"user_id": ctx.user_id, "payload": payload})
        async with self.pool.acquire() as con, con.transaction():
            old = await con.fetch(
                "UPDATE proposals SET status='superseded', superseded_by=$1, updated_at=now() "
                "WHERE ns=$2 AND user_id=$3 AND conversation_id=$4 AND status='pending' RETURNING id",
                pid, ctx.ns, ctx.user_id, uuid.UUID(ctx.conversation_id))
            await con.execute(
                "INSERT INTO proposals (id, ns, user_id, tenant_id, conversation_id, request_id, payload, content_hash, status) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'pending')",
                pid, ctx.ns, ctx.user_id, ctx.tenant_id, uuid.UUID(ctx.conversation_id),
                uuid.UUID(ctx.request_id) if ctx.request_id else None, payload, h)
        return {"proposal_id": str(pid), "content_hash": h, "superseded": [str(r["id"]) for r in old]}

    async def get(self, ns: str, user_id: str, proposal_id: str) -> dict:
        r = await self.pool.fetchrow("SELECT * FROM proposals WHERE id=$1 AND ns=$2 AND user_id=$3",
                                     uuid.UUID(proposal_id), ns, user_id)
        return proposal_out(r) if r else None

    async def latest(self, ns: str, user_id: str, conversation_id: str) -> dict:
        r = await self.pool.fetchrow(
            "SELECT * FROM proposals WHERE ns=$1 AND user_id=$2 AND conversation_id=$3 ORDER BY created_at DESC LIMIT 1",
            ns, user_id, uuid.UUID(conversation_id))
        return proposal_out(r) if r else None

    async def confirm(self, ctx, proposal_id: str, content_hash: str, idempotency_key: str) -> dict:
        try:
            pid = uuid.UUID(proposal_id)
        except ValueError:
            raise ConfirmError(404, "proposal_not_found", "proposal not found")

        async with self.pool.acquire() as con, con.transaction():
            prev = await con.fetchrow("SELECT * FROM confirmations WHERE ns=$1 AND user_id=$2 AND key=$3 FOR UPDATE",
                                      ctx.ns, ctx.user_id, idempotency_key)
            if prev and (prev["proposal_id"] != pid or prev["content_hash"] != content_hash):
                raise ConfirmError(409, "idempotency_key_conflict",
                                   "this idempotency_key was already used for another proposal or content")
            p = await con.fetchrow("SELECT * FROM proposals WHERE id=$1 FOR UPDATE", pid)
            if p is None or p["ns"] != ctx.ns or p["user_id"] != ctx.user_id:
                raise ConfirmError(404, "proposal_not_found", "proposal not found")
            if p["content_hash"] != content_hash:
                raise ConfirmError(409, "content_mismatch", "content hash does not match the proposal")
            if p["status"] == "superseded":
                raise ConfirmError(409, "proposal_superseded", "proposal was changed; confirm the new version",
                                   {"superseded_by": str(p["superseded_by"])})
            if p["status"] == "created":
                await con.execute(
                    "INSERT INTO confirmations (ns, user_id, key, proposal_id, content_hash, status, ticket_id) "
                    "VALUES ($1,$2,$3,$4,$5,'done',$6) ON CONFLICT DO NOTHING",
                    ctx.ns, ctx.user_id, idempotency_key, pid, content_hash, p["ticket_id"])
                return {"proposal_id": proposal_id, "ticket_id": p["ticket_id"], "replayed": True, "status": "created"}
            await con.execute("UPDATE proposals SET status='confirming', updated_at=now() WHERE id=$1", pid)
            await con.execute(
                "INSERT INTO confirmations (ns, user_id, key, proposal_id, content_hash, status) "
                "VALUES ($1,$2,$3,$4,$5,'in_progress') ON CONFLICT DO NOTHING",
                ctx.ns, ctx.user_id, idempotency_key, pid, content_hash)
            payload = p["payload"]

        t0 = time.perf_counter()
        status, ticket, err = "ok", None, None
        try:
            ticket, replay = await self.domain.create_ticket(payload, ctx.token, ctx.ns, f"proposal:{proposal_id}", ctx.fault)
        except OutcomeUnknown as e:
            status, err = "outcome_unknown", e
        except DomainError as e:
            status, err = "failed", e
        finally:
            await self.pool.execute(
                "INSERT INTO tool_calls (request_id, step, name, args, status, error_code, result, duration_ms) "
                "VALUES (NULL, NULL, 'create_ticket', $1, $2, $3, $4, $5)",
                {"proposal_id": proposal_id, "idempotency_key": idempotency_key, "ns": ctx.ns, "user_id": ctx.user_id},
                status, getattr(err, "code", None), ticket, (time.perf_counter() - t0) * 1000)

        if status == "outcome_unknown":
            # предложение остаётся в 'confirming'; повтор с тем же ключом дойдёт до того же обращения
            raise ConfirmError(504, "write_outcome_unknown",
                               "ticket creation result was lost; retry with the same idempotency_key")
        if status == "failed":
            await self.pool.execute("UPDATE proposals SET status='failed', updated_at=now() WHERE id=$1", pid)
            await self.pool.execute("UPDATE confirmations SET status='failed' WHERE ns=$1 AND user_id=$2 AND key=$3",
                                    ctx.ns, ctx.user_id, idempotency_key)
            raise ConfirmError(502, err.code, err.message or "domain API rejected the ticket")

        await self.pool.execute("UPDATE proposals SET status='created', ticket_id=$2, updated_at=now() WHERE id=$1",
                                pid, ticket["ticket_id"])
        await self.pool.execute("UPDATE confirmations SET status='done', ticket_id=$4 WHERE ns=$1 AND user_id=$2 AND key=$3",
                                ctx.ns, ctx.user_id, idempotency_key, ticket["ticket_id"])
        return {"proposal_id": proposal_id, "ticket_id": ticket["ticket_id"], "replayed": replay, "status": "created",
                "ticket": ticket}
