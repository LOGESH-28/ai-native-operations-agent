"""initial schema

Revision ID: 0001
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATEMENTS = [
    # ---------------------------------------------------------------- documents
    """CREATE TABLE documents (
        tenant_id   text NOT NULL,
        document_id text NOT NULL,
        version     integer NOT NULL,
        status      text NOT NULL CHECK (status IN ('active','superseded')),
        authority   text NOT NULL CHECK (authority IN ('policy','reference','untrusted')),
        title       text NOT NULL,
        text        text NOT NULL,
        PRIMARY KEY (tenant_id, document_id, version)
    )""",
    "CREATE INDEX ix_documents_retrieval ON documents (tenant_id, status, authority)",
    # --------------------------------------------------------------------- runs
    """CREATE TABLE runs (
        id          text PRIMARY KEY CHECK (length(id) <= 128),
        tenant_id   text NOT NULL,
        request_id  text NOT NULL,
        fingerprint text NOT NULL,
        message     text NOT NULL,
        payment_id  text,
        status      text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued','running','succeeded','failed')),
        result      jsonb,
        error       jsonb,
        model_calls integer NOT NULL DEFAULT 0 CHECK (model_calls BETWEEN 0 AND 6),
        tool_calls  integer NOT NULL DEFAULT 0 CHECK (tool_calls BETWEEN 0 AND 3),
        repairs     integer NOT NULL DEFAULT 0 CHECK (repairs BETWEEN 0 AND 1),
        trace_seq   integer NOT NULL DEFAULT 0,
        created_at  timestamptz NOT NULL DEFAULT now(),
        started_at  timestamptz,
        finished_at timestamptz,
        CONSTRAINT uq_runs_tenant_request UNIQUE (tenant_id, request_id),
        CONSTRAINT ck_result_iff_succeeded CHECK ((status = 'succeeded') = (result IS NOT NULL))
    )""",
    # A succeeded run's result can never change (approval only touches the action row).
    """CREATE FUNCTION runs_result_immutable() RETURNS trigger AS $$
    BEGIN
        IF OLD.status IN ('succeeded','failed') AND NEW.status IS DISTINCT FROM OLD.status THEN
            RAISE EXCEPTION 'terminal run status is immutable';
        END IF;
        IF OLD.status = 'succeeded' AND NEW.result IS DISTINCT FROM OLD.result THEN
            RAISE EXCEPTION 'run result is immutable';
        END IF;
        RETURN NEW;
    END $$ LANGUAGE plpgsql""",
    """CREATE TRIGGER trg_runs_result_immutable BEFORE UPDATE ON runs
       FOR EACH ROW EXECUTE FUNCTION runs_result_immutable()""",
    # ------------------------------------------------------------------ actions
    """CREATE TABLE actions (
        id                text PRIMARY KEY,
        run_id            text NOT NULL UNIQUE REFERENCES runs(id),
        tenant_id         text NOT NULL,
        type              text NOT NULL CHECK (type = 'create_followup'),
        payment_id        text NOT NULL,
        reason            text NOT NULL CHECK (length(reason) BETWEEN 1 AND 500),
        payload_canonical text NOT NULL,
        payload_hash      text NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
        idempotency_key   text NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 1 AND 128),
        status            text NOT NULL DEFAULT 'pending_approval'
                          CHECK (status IN ('pending_approval','approved','executing','completed','failed')),
        error             jsonb,
        created_at        timestamptz NOT NULL DEFAULT now(),
        updated_at        timestamptz NOT NULL DEFAULT now()
    )""",
    # The approved arguments are immutable at the database level as well.
    """CREATE FUNCTION actions_payload_immutable() RETURNS trigger AS $$
    BEGIN
        IF NEW.run_id <> OLD.run_id OR NEW.tenant_id <> OLD.tenant_id OR NEW.type <> OLD.type
           OR NEW.payment_id <> OLD.payment_id OR NEW.reason <> OLD.reason
           OR NEW.payload_canonical <> OLD.payload_canonical OR NEW.payload_hash <> OLD.payload_hash
           OR NEW.idempotency_key <> OLD.idempotency_key THEN
            RAISE EXCEPTION 'action payload is immutable';
        END IF;
        RETURN NEW;
    END $$ LANGUAGE plpgsql""",
    """CREATE TRIGGER trg_actions_payload_immutable BEFORE UPDATE ON actions
       FOR EACH ROW EXECUTE FUNCTION actions_payload_immutable()""",
    # ---------------------------------------------------------------- approvals
    """CREATE TABLE approvals (
        id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        action_id       text NOT NULL UNIQUE REFERENCES actions(id),
        tenant_id       text NOT NULL,
        approver_key_id text NOT NULL,
        role            text NOT NULL CHECK (role = 'reviewer'),
        payload_hash    text NOT NULL,
        idempotency_key text NOT NULL,
        approved_at     timestamptz NOT NULL DEFAULT now()
    )""",
    # ------------------------------------------------------ execution receipts
    """CREATE TABLE execution_receipts (
        action_id       text PRIMARY KEY REFERENCES actions(id),
        idempotency_key text NOT NULL,
        receipt         jsonb NOT NULL,
        created_at      timestamptz NOT NULL DEFAULT now()
    )""",
    # --------------------------------------------------------------------- jobs
    """CREATE TABLE jobs (
        id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        kind             text NOT NULL CHECK (kind IN ('run','execute_action')),
        run_id           text NOT NULL REFERENCES runs(id),
        action_id        text REFERENCES actions(id),
        dedupe_key       text NOT NULL UNIQUE,
        state            text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','failed')),
        available_at     timestamptz NOT NULL DEFAULT now(),
        lease_expires_at timestamptz,
        claimed_by       text,
        attempts         integer NOT NULL DEFAULT 0,
        last_error       text,
        created_at       timestamptz NOT NULL DEFAULT now(),
        finished_at      timestamptz
    )""",
    "CREATE INDEX ix_jobs_claim ON jobs (state, available_at, id)",
    # ------------------------------------------------------------- trace events
    """CREATE TABLE trace_events (
        id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        run_id text NOT NULL REFERENCES runs(id),
        seq    integer NOT NULL,
        type   text NOT NULL,
        at     timestamptz NOT NULL DEFAULT clock_timestamp(),
        data   jsonb NOT NULL DEFAULT '{}'::jsonb,
        CONSTRAINT uq_trace_run_seq UNIQUE (run_id, seq)
    )""",
]


def upgrade() -> None:
    for stmt in STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    for t in ("trace_events", "jobs", "execution_receipts", "approvals", "actions", "runs", "documents"):
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    op.execute("DROP FUNCTION IF EXISTS actions_payload_immutable()")
    op.execute("DROP FUNCTION IF EXISTS runs_result_immutable()")
