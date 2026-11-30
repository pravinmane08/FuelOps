-- Synthetic PostgreSQL dashboard keyset cursor and scoped query index.
-- Existing shift facts receive deterministic identity values; no business
-- timestamps or actor identities are fabricated by this migration.
ALTER TABLE fuelops_shift_open
    ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY;

CREATE UNIQUE INDEX fuelops_shift_open_id
    ON fuelops_shift_open (id);

CREATE INDEX fuelops_shift_open_scope
    ON fuelops_shift_open (tenant, station, product, id);
