-- Latest synthetic pool snapshot per worker process; not a business audit table.
CREATE TABLE fuelops_operations_metrics_worker_snapshot (
    worker_instance_id uuid PRIMARY KEY,
    captured_at timestamptz NOT NULL,
    pool_snapshot jsonb NOT NULL,
    CONSTRAINT fuelops_operations_metrics_worker_id_check
        CHECK (worker_instance_id <> '00000000-0000-0000-0000-000000000000'::uuid),
    CONSTRAINT fuelops_operations_metrics_pool_snapshot_object_check
        CHECK (jsonb_typeof(pool_snapshot) = 'object'),
    CONSTRAINT fuelops_operations_metrics_pool_snapshot_keys_check
        CHECK (
            pool_snapshot ?& ARRAY[
                'max_size', 'total', 'idle', 'leased', 'creating',
                'waiting', 'closed', 'counters'
            ]::text[]
            AND (pool_snapshot - ARRAY[
                'max_size', 'total', 'idle', 'leased', 'creating',
                'waiting', 'closed', 'counters'
            ]::text[]) = '{}'::jsonb
            AND jsonb_typeof(pool_snapshot -> 'counters') = 'object'
            AND (pool_snapshot -> 'counters') ?& ARRAY[
                'acquisitions', 'created', 'reused', 'waits',
                'acquire_timeouts', 'connect_failures', 'discarded',
                'closed_idle'
            ]::text[]
            AND ((pool_snapshot -> 'counters') - ARRAY[
                'acquisitions', 'created', 'reused', 'waits',
                'acquire_timeouts', 'connect_failures', 'discarded',
                'closed_idle'
            ]::text[]) = '{}'::jsonb
        )
);

CREATE INDEX fuelops_operations_metrics_worker_captured_at_idx
    ON fuelops_operations_metrics_worker_snapshot (captured_at);
