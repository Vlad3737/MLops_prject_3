import asyncio
import json

import asyncpg

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id uuid PRIMARY KEY,
    ns text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    active_request_id uuid,
    lock_until timestamptz
);
CREATE INDEX IF NOT EXISTS conversations_owner ON conversations (ns, user_id);

-- в истории только завершённые реплики; незавершённый ответ живёт в requests.partial_text
CREATE TABLE IF NOT EXISTS messages (
    id bigserial PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations(id),
    role text NOT NULL CHECK (role IN ('user', 'assistant')),
    content text NOT NULL,
    request_id uuid,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_conv ON messages (conversation_id, id);

CREATE TABLE IF NOT EXISTS requests (
    id uuid PRIMARY KEY,
    ns text NOT NULL,
    user_id text NOT NULL,
    conversation_id uuid NOT NULL REFERENCES conversations(id),
    idempotency_key text,
    message_hash text NOT NULL,
    state text NOT NULL CHECK (state IN ('running', 'completed', 'cancelled', 'failed', 'limit_reached')),
    stop_reason text,
    manifest jsonb NOT NULL,
    trace_id text,
    received_at timestamptz NOT NULL DEFAULT now(),
    first_text_at timestamptz,
    finished_at timestamptz,
    error_code text,
    error_detail text,
    partial_text text NOT NULL DEFAULT '',
    final_text text,
    llm_calls integer NOT NULL DEFAULT 0,
    llm_retries integer NOT NULL DEFAULT 0,
    tool_calls integer NOT NULL DEFAULT 0,
    input_tokens integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    cost_usd double precision,
    cost_note text,
    sources jsonb NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS requests_ns ON requests (ns, received_at);

-- ключ идемпотентности пользовательского запроса: (ns, user, conversation, key)
CREATE TABLE IF NOT EXISTS chat_idempotency (
    ns text NOT NULL,
    user_id text NOT NULL,
    conversation_id uuid NOT NULL,
    key text NOT NULL,
    message_hash text NOT NULL,
    latest_request_id uuid NOT NULL,
    attempts integer NOT NULL DEFAULT 1,
    PRIMARY KEY (ns, user_id, conversation_id, key)
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id bigserial PRIMARY KEY,
    request_id uuid NOT NULL REFERENCES requests(id),
    step integer NOT NULL,
    attempt integer NOT NULL,
    model text NOT NULL,
    prompt_version text NOT NULL,
    params jsonb NOT NULL,
    status text NOT NULL,
    error text,
    input_tokens integer,
    output_tokens integer,
    tokens_source text,
    started_at timestamptz NOT NULL,
    first_chunk_ms double precision,
    duration_ms double precision,
    cost_usd double precision,
    cost_note text,
    snapshot jsonb NOT NULL,
    response jsonb
);
CREATE INDEX IF NOT EXISTS llm_calls_req ON llm_calls (request_id);

CREATE TABLE IF NOT EXISTS tool_calls (
    id bigserial PRIMARY KEY,
    request_id uuid REFERENCES requests(id),
    step integer,
    name text NOT NULL,
    args jsonb NOT NULL,
    status text NOT NULL,
    error_code text,
    result jsonb,
    started_at timestamptz NOT NULL DEFAULT now(),
    duration_ms double precision
);
CREATE INDEX IF NOT EXISTS tool_calls_req ON tool_calls (request_id);

-- источник истины для памяти; Qdrant хранит только производный индекс
CREATE TABLE IF NOT EXISTS memories (
    id uuid PRIMARY KEY,
    ns text NOT NULL,
    user_id text NOT NULL,
    key text NOT NULL,
    value text NOT NULL,
    version integer NOT NULL DEFAULT 1,
    deleted boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS memories_active_key ON memories (ns, user_id, key) WHERE NOT deleted;

CREATE TABLE IF NOT EXISTS proposals (
    id uuid PRIMARY KEY,
    ns text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    conversation_id uuid NOT NULL,
    request_id uuid,
    payload jsonb NOT NULL,
    content_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'superseded', 'confirming', 'created', 'failed')),
    superseded_by uuid,
    ticket_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS confirmations (
    ns text NOT NULL,
    user_id text NOT NULL,
    key text NOT NULL,
    proposal_id uuid NOT NULL,
    content_hash text NOT NULL,
    status text NOT NULL,
    ticket_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ns, user_id, key)
);

CREATE TABLE IF NOT EXISTS kb_documents (
    document_id text NOT NULL,
    version integer NOT NULL,
    title text NOT NULL,
    text text NOT NULL,
    scope text NOT NULL,
    tenant_id text,
    status text NOT NULL,
    source_kind text NOT NULL,
    content_hash text NOT NULL,
    collection text NOT NULL,
    index_version text,
    indexed_at timestamptz,
    PRIMARY KEY (collection, document_id, version)
);
"""


async def connect(url: str, attempts: int = 30) -> asyncpg.Pool:
    async def init(con):
        await con.set_type_codec("jsonb", encoder=lambda v: json.dumps(v, ensure_ascii=False, default=str),
                                 decoder=json.loads, schema="pg_catalog")

    last = None
    for _ in range(attempts):
        try:
            pool = await asyncpg.create_pool(url, min_size=1, max_size=20, init=init)
            async with pool.acquire() as con:
                await con.execute("SELECT pg_advisory_lock(7001)")
                try:
                    await con.execute(SCHEMA)
                finally:
                    await con.execute("SELECT pg_advisory_unlock(7001)")
            return pool
        except (OSError, asyncpg.PostgresError) as e:
            last = e
            await asyncio.sleep(1)
    raise RuntimeError(f"postgres is not reachable: {last}")
