-- Durable mirror of the valve-zone signing reconciliation ledger
-- (src/domain/valve_signing.py).  One row per pending-inspection batch;
-- `state` is the JSON snapshot produced by ValveLedger.export_state().
-- Concurrent 入账 (estimate posts) and 签发 (issue) transactions serialize on
-- the row lock taken with SELECT ... FOR UPDATE, giving the same effective
-- ordering guarantee as the in-process engine lock.
CREATE TABLE valve_ledgers (
    id uuid PRIMARY KEY,
    name text,
    dataset_id uuid REFERENCES datasets(id),
    run_id uuid REFERENCES runs(id),
    created_by uuid REFERENCES users(id),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','halted')),
    seq bigint NOT NULL DEFAULT 0,
    state jsonb NOT NULL CHECK (jsonb_typeof(state) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX valve_ledgers_recent ON valve_ledgers (created_at DESC, id DESC);
CREATE INDEX valve_ledgers_dataset ON valve_ledgers (dataset_id, created_at DESC);
CREATE INDEX valve_ledgers_run ON valve_ledgers (run_id, created_at DESC);
