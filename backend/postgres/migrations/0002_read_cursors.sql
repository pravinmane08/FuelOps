-- Add stable keyset cursors and synthetic capture timestamps for read pages.
-- Existing rows receive migration-time timestamps, not historical event times.
ALTER TABLE fuelops_shift_open
    ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    ADD COLUMN created_at timestamptz NOT NULL DEFAULT transaction_timestamp();
ALTER TABLE fuelops_shift_close
    ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    ADD COLUMN created_at timestamptz NOT NULL DEFAULT transaction_timestamp();
ALTER TABLE fuelops_shift_approval
    ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    ADD COLUMN created_at timestamptz NOT NULL DEFAULT transaction_timestamp();
ALTER TABLE fuelops_stock_movement
    ADD COLUMN created_at timestamptz NOT NULL DEFAULT transaction_timestamp();

CREATE INDEX fuelops_shift_open_scope
    ON fuelops_shift_open (tenant, station, product, id);
