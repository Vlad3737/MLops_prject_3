"""NimbusDesk domain API: accounts, service statuses and tickets.

Small standalone HTTP service on top of data/service_state.json.
State lives in its own PostgreSQL database (`domain`) and is split by
namespace: `default` is the "production" space, eval/test runs create
their own namespaces via /admin/namespaces/{ns}/reset.
"""
import asyncio
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

DATABASE_URL = os.environ.get("DOMAIN_DATABASE_URL", "postgresql://nimbus:nimbus@postgres:5432/domain")
STATE_FILE = Path(os.environ.get("DOMAIN_STATE_FILE", "/data/service_state.json"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
FAULTS_ENABLED = os.environ.get("FAULTS_ENABLED", "0") == "1"
LOST_WRITE_DELAY_S = float(os.environ.get("FAULT_LOST_WRITE_DELAY_S", "6"))

SERVICE_IDS = {"upload", "auth", "search"}
TICKET_RE = re.compile(r"^T\d{1,8}$")
NS_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,80}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS namespaces (
    ns text PRIMARY KEY,
    next_ticket_no integer NOT NULL DEFAULT 1000,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS identities (
    ns text NOT NULL REFERENCES namespaces(ns) ON DELETE CASCADE,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    role text NOT NULL,
    PRIMARY KEY (ns, user_id)
);
CREATE TABLE IF NOT EXISTS accounts (
    ns text NOT NULL REFERENCES namespaces(ns) ON DELETE CASCADE,
    tenant_id text NOT NULL,
    name text NOT NULL,
    plan text NOT NULL,
    region text NOT NULL,
    storage_used_gib integer NOT NULL,
    storage_limit_gib integer NOT NULL,
    PRIMARY KEY (ns, tenant_id)
);
CREATE TABLE IF NOT EXISTS service_statuses (
    ns text NOT NULL REFERENCES namespaces(ns) ON DELETE CASCADE,
    service_id text NOT NULL,
    region text NOT NULL,
    status text NOT NULL,
    incident_id text,
    description text NOT NULL,
    PRIMARY KEY (ns, service_id, region)
);
CREATE TABLE IF NOT EXISTS tickets (
    ns text NOT NULL REFERENCES namespaces(ns) ON DELETE CASCADE,
    ticket_id text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    service_id text NOT NULL,
    subject text NOT NULL,
    description text NOT NULL,
    priority text NOT NULL,
    status text NOT NULL,
    seeded boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ns, ticket_id)
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    ns text NOT NULL REFERENCES namespaces(ns) ON DELETE CASCADE,
    user_id text NOT NULL,
    key text NOT NULL,
    request_hash text NOT NULL,
    ticket_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ns, user_id, key)
);
"""


def load_tokens() -> dict:
    # AUTH_TOKENS="alice:tok1,anton:tok2" -> {"tok1": "alice", ...}
    raw = os.environ.get("AUTH_TOKENS", "")
    out = {}
    for pair in raw.split(","):
        if ":" in pair:
            user, token = pair.split(":", 1)
            out[token.strip()] = user.strip()
    return out


TOKENS = load_tokens()
pool: asyncpg.Pool = None
_faults_fired: set = set()


@asynccontextmanager
async def lifespan(app):
    global pool
    for attempt in range(30):
        try:
            pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
            break
        except (OSError, asyncpg.PostgresError):
            await asyncio.sleep(1)
    else:
        raise RuntimeError("postgres is not reachable")
    async with pool.acquire() as con:
        await con.execute("SELECT pg_advisory_lock(42)")
        try:
            await con.execute(SCHEMA)
        finally:
            await con.execute("SELECT pg_advisory_unlock(42)")
    yield
    await pool.close()


app = FastAPI(title="NimbusDesk domain API", version="1.0.0", lifespan=lifespan)


def api_error(status: int, code: str, message: str):
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


class Caller(BaseModel):
    ns: str
    user_id: str
    tenant_id: str
    role: str


async def caller(authorization: str = Header(default=""), x_namespace: str = Header(default="default")) -> Caller:
    token = authorization.removeprefix("Bearer ").strip()
    user_id = TOKENS.get(token)
    if not token or user_id is None:
        api_error(401, "unauthorized", "unknown or missing token")
    if not NS_RE.match(x_namespace):
        api_error(400, "bad_namespace", "invalid namespace")
    row = await pool.fetchrow(
        "SELECT tenant_id, role FROM identities WHERE ns=$1 AND user_id=$2", x_namespace, user_id
    )
    if row is None:
        api_error(403, "unknown_identity", "identity is not registered in this namespace")
    return Caller(ns=x_namespace, user_id=user_id, tenant_id=row["tenant_id"], role=row["role"])


def require_admin(authorization: str = Header(default="")):
    if not ADMIN_TOKEN or authorization.removeprefix("Bearer ").strip() != ADMIN_TOKEN:
        api_error(401, "unauthorized", "admin token required")


async def maybe_fault(request: Request, kind: str, scope: str) -> bool:
    """Fault injection for tests. Each (namespace, fault, scope) fires once."""
    if not FAULTS_ENABLED:
        return False
    if request.headers.get("x-fault") != kind:
        return False
    marker = (request.headers.get("x-namespace", "default"), kind, scope)
    if marker in _faults_fired:
        return False
    _faults_fired.add(marker)
    return True


@app.get("/health")
async def health():
    await pool.fetchval("SELECT 1")
    return {"status": "ok"}


@app.get("/api/v1/me")
async def me(c: Caller = Depends(caller)):
    return c.model_dump(exclude={"ns"})


@app.get("/api/v1/account")
async def get_account(request: Request, c: Caller = Depends(caller)):
    if await maybe_fault(request, "http_503_once", "account"):
        return JSONResponse({"detail": {"code": "unavailable", "message": "injected"}}, status_code=503)
    row = await pool.fetchrow("SELECT * FROM accounts WHERE ns=$1 AND tenant_id=$2", c.ns, c.tenant_id)
    if row is None:
        api_error(404, "account_not_found", "account not found")
    data = dict(row)
    data.pop("ns")
    return data


@app.get("/api/v1/services/{service_id}/status")
async def get_service_status(service_id: str, request: Request, c: Caller = Depends(caller)):
    if service_id not in SERVICE_IDS:
        api_error(422, "unknown_service", f"service_id must be one of {sorted(SERVICE_IDS)}")
    if await maybe_fault(request, "http_503_once", "status"):
        return JSONResponse({"detail": {"code": "unavailable", "message": "injected"}}, status_code=503)
    region = await pool.fetchval("SELECT region FROM accounts WHERE ns=$1 AND tenant_id=$2", c.ns, c.tenant_id)
    row = await pool.fetchrow(
        "SELECT service_id, region, status, incident_id, description FROM service_statuses "
        "WHERE ns=$1 AND service_id=$2 AND region=$3",
        c.ns, service_id, region,
    )
    if row is None:
        api_error(404, "status_not_found", "no status for this service in account region")
    return dict(row)


def ticket_out(row) -> dict:
    d = dict(row)
    for k in ("ns", "seeded"):
        d.pop(k, None)
    d["created_at"] = d["created_at"].isoformat()
    return d


@app.get("/api/v1/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, c: Caller = Depends(caller)):
    if not TICKET_RE.match(ticket_id):
        api_error(422, "bad_ticket_id", "ticket_id must look like T123")
    row = await pool.fetchrow("SELECT * FROM tickets WHERE ns=$1 AND ticket_id=$2", c.ns, ticket_id)
    # чужая организация и чужое обращение выглядят одинаково: не раскрываем существование
    if row is None or row["tenant_id"] != c.tenant_id:
        api_error(404, "ticket_not_accessible", "ticket not found or not accessible")
    if c.role != "operator" and row["user_id"] != c.user_id:
        api_error(404, "ticket_not_accessible", "ticket not found or not accessible")
    return ticket_out(row)


class TicketIn(BaseModel):
    service_id: str = Field(pattern=r"^(upload|auth|search)$")
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=4000)
    priority: str = Field(pattern=r"^P[123]$")


@app.post("/api/v1/tickets")
async def create_ticket(
    body: TicketIn,
    request: Request,
    c: Caller = Depends(caller),
    idempotency_key: str = Header(default=""),
):
    if not (1 <= len(idempotency_key) <= 200):
        api_error(400, "idempotency_key_required", "Idempotency-Key header is required")
    req_hash = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    async with pool.acquire() as con:
        async with con.transaction():
            # сериализуем создание по ключу, чтобы два параллельных повтора не создали два обращения
            await con.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"{c.ns}/{c.user_id}/{idempotency_key}")
            prev = await con.fetchrow(
                "SELECT request_hash, ticket_id FROM idempotency_keys WHERE ns=$1 AND user_id=$2 AND key=$3",
                c.ns, c.user_id, idempotency_key,
            )
            if prev is not None:
                if prev["request_hash"] != req_hash:
                    api_error(409, "idempotency_key_conflict", "key was already used with different content")
                row = await con.fetchrow("SELECT * FROM tickets WHERE ns=$1 AND ticket_id=$2", c.ns, prev["ticket_id"])
                return JSONResponse(ticket_out(row), headers={"Idempotent-Replay": "true"})

            no = await con.fetchval(
                "UPDATE namespaces SET next_ticket_no = next_ticket_no + 1 WHERE ns=$1 RETURNING next_ticket_no - 1",
                c.ns,
            )
            ticket_id = f"T{no}"
            row = await con.fetchrow(
                "INSERT INTO tickets (ns, ticket_id, user_id, tenant_id, service_id, subject, description, priority, status) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'open') RETURNING *",
                c.ns, ticket_id, c.user_id, c.tenant_id, body.service_id, body.subject, body.description, body.priority,
            )
            await con.execute(
                "INSERT INTO idempotency_keys (ns, user_id, key, request_hash, ticket_id) VALUES ($1,$2,$3,$4,$5)",
                c.ns, c.user_id, idempotency_key, req_hash, ticket_id,
            )

    if await maybe_fault(request, "lost_write_response_once", idempotency_key):
        # запись уже зафиксирована; держим соединение дольше таймаута клиента,
        # чтобы клиент не получил ответ
        await asyncio.sleep(LOST_WRITE_DELAY_S)
    return JSONResponse(ticket_out(row), status_code=201)


# ---------------------------------------------------------------- admin


async def load_state_into(con, ns: str, state: dict):
    await con.execute("INSERT INTO namespaces (ns) VALUES ($1) ON CONFLICT DO NOTHING", ns)
    for i in state["identities"]:
        await con.execute(
            "INSERT INTO identities VALUES ($1,$2,$3,$4) ON CONFLICT (ns, user_id) DO NOTHING",
            ns, i["user_id"], i["tenant_id"], i["role"],
        )
    for a in state["accounts"]:
        await con.execute(
            "INSERT INTO accounts VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (ns, tenant_id) DO NOTHING",
            ns, a["tenant_id"], a["name"], a["plan"], a["region"], a["storage_used_gib"], a["storage_limit_gib"],
        )
    for s in state["service_statuses"]:
        await con.execute(
            "INSERT INTO service_statuses VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (ns, service_id, region) DO NOTHING",
            ns, s["service_id"], s["region"], s["status"], s["incident_id"], s["description"],
        )
    for t in state["tickets"]:
        await con.execute(
            "INSERT INTO tickets (ns, ticket_id, user_id, tenant_id, service_id, subject, description, priority, status, seeded) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,true) ON CONFLICT (ns, ticket_id) DO NOTHING",
            ns, t["ticket_id"], t["user_id"], t["tenant_id"], t["service_id"], t["subject"],
            t["description"], t["priority"], t["status"],
        )


def read_state(override: dict = None) -> dict:
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if override:
        # для сценариев с изменёнными предметными данными: подмена тарифа/статуса
        for acc in state["accounts"]:
            acc.update(override.get("accounts", {}).get(acc["tenant_id"], {}))
        for st in state["service_statuses"]:
            st.update(override.get("service_statuses", {}).get(f'{st["service_id"]}/{st["region"]}', {}))
    return state


@app.post("/admin/seed", dependencies=[Depends(require_admin)])
async def seed():
    """Idempotent load of the supplied state into `default`; new tickets are kept."""
    async with pool.acquire() as con:
        async with con.transaction():
            await load_state_into(con, "default", read_state())
        counts = {
            t: await con.fetchval(f"SELECT count(*) FROM {t} WHERE ns='default'")
            for t in ("identities", "accounts", "service_statuses", "tickets")
        }
    return {"namespace": "default", "counts": counts}


class ResetIn(BaseModel):
    override: dict = Field(default_factory=dict)


@app.post("/admin/namespaces/{ns}/reset", dependencies=[Depends(require_admin)])
async def reset_namespace(ns: str, body: ResetIn = ResetIn()):
    if not NS_RE.match(ns) or ns == "default":
        api_error(400, "bad_namespace", "reset is allowed only for non-default namespaces")
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("DELETE FROM namespaces WHERE ns=$1", ns)
            await load_state_into(con, ns, read_state(body.override))
    return {"namespace": ns, "status": "reset"}


@app.get("/admin/namespaces/{ns}/tickets", dependencies=[Depends(require_admin)])
async def list_tickets(ns: str):
    rows = await pool.fetch("SELECT * FROM tickets WHERE ns=$1 ORDER BY created_at, ticket_id", ns)
    return {"tickets": [ticket_out(r) | {"seeded": r["seeded"]} for r in rows]}
