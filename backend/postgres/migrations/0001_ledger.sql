-- Synthetic PostgreSQL reference migration. Apply only to an isolated schema.
-- All writes for a station take the same transaction-scoped row lock.
CREATE TABLE fuelops_station_scope (
    tenant text NOT NULL,
    station text NOT NULL,
    PRIMARY KEY (tenant, station)
);

CREATE TABLE fuelops_shift_open (
    tenant text NOT NULL,
    station text NOT NULL,
    shift_id text NOT NULL,
    product text NOT NULL,
    opening_milli bigint NOT NULL CHECK (opening_milli >= 0),
    actor text NOT NULL,
    idempotency_key text NOT NULL,
    PRIMARY KEY (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key)
);

CREATE TABLE fuelops_stock_movement (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant text NOT NULL,
    station text NOT NULL,
    product text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('RECEIPT', 'DISPENSE')),
    quantity_milli bigint NOT NULL CHECK (quantity_milli > 0),
    reference text NOT NULL,
    actor text NOT NULL,
    idempotency_key text NOT NULL,
    UNIQUE (tenant, station, idempotency_key)
);
CREATE INDEX fuelops_movement_scope
    ON fuelops_stock_movement (tenant, station, product, id);

CREATE TABLE fuelops_shift_close (
    tenant text NOT NULL,
    station text NOT NULL,
    shift_id text NOT NULL,
    product text NOT NULL,
    opening_milli bigint NOT NULL CHECK (opening_milli >= 0),
    closing_milli bigint NOT NULL CHECK (closing_milli >= opening_milli),
    rate_paise bigint NOT NULL CHECK (rate_paise > 0),
    collected_paise bigint NOT NULL CHECK (collected_paise >= 0),
    ledger_dispensed_milli bigint NOT NULL DEFAULT 0 CHECK (ledger_dispensed_milli >= 0),
    expected_paise bigint NOT NULL DEFAULT 0 CHECK (expected_paise >= 0),
    actor text NOT NULL,
    idempotency_key text NOT NULL,
    PRIMARY KEY (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key),
    FOREIGN KEY (tenant, station, shift_id)
        REFERENCES fuelops_shift_open (tenant, station, shift_id)
);

CREATE TABLE fuelops_shift_approval (
    tenant text NOT NULL,
    station text NOT NULL,
    shift_id text NOT NULL,
    actor text NOT NULL,
    idempotency_key text NOT NULL,
    PRIMARY KEY (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key),
    FOREIGN KEY (tenant, station, shift_id)
        REFERENCES fuelops_shift_close (tenant, station, shift_id)
);

-- The lock is held until transaction end. Under READ COMMITTED, subsequent
-- statements in these VOLATILE trigger functions see the committed predecessor.
-- The station row also serializes the stock balance check across products.
CREATE FUNCTION fuelops_lock_station(p_tenant text, p_station text)
RETURNS void LANGUAGE plpgsql VOLATILE AS $$
BEGIN
    INSERT INTO fuelops_station_scope (tenant, station)
    VALUES (p_tenant, p_station) ON CONFLICT DO NOTHING;
    PERFORM 1 FROM fuelops_station_scope
      WHERE tenant = p_tenant AND station = p_station FOR UPDATE;
END;
$$;

CREATE FUNCTION fuelops_guard_open()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
BEGIN
    PERFORM fuelops_lock_station(NEW.tenant, NEW.station);
    RETURN NEW;
END;
$$;

CREATE FUNCTION fuelops_guard_movement()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    balance numeric;
BEGIN
    PERFORM fuelops_lock_station(NEW.tenant, NEW.station);
    IF NEW.kind = 'DISPENSE' THEN
        IF EXISTS (
            SELECT 1 FROM fuelops_shift_close
             WHERE tenant = NEW.tenant AND station = NEW.station
               AND shift_id = NEW.reference
        ) THEN
            RAISE EXCEPTION 'shift_already_closed' USING ERRCODE = 'P0001';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM fuelops_shift_open
             WHERE tenant = NEW.tenant AND station = NEW.station
               AND shift_id = NEW.reference AND product = NEW.product
        ) THEN
            RAISE EXCEPTION 'shift_not_open_or_product_mismatch' USING ERRCODE = 'P0001';
        END IF;
        SELECT COALESCE(SUM(CASE kind WHEN 'RECEIPT' THEN quantity_milli
                                      ELSE -quantity_milli END), 0)
          INTO balance FROM fuelops_stock_movement
         WHERE tenant = NEW.tenant AND station = NEW.station AND product = NEW.product;
        IF NEW.quantity_milli > balance THEN
            RAISE EXCEPTION 'insufficient_stock' USING ERRCODE = 'P0001';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION fuelops_guard_close()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    opened fuelops_shift_open%ROWTYPE;
    expected numeric;
BEGIN
    PERFORM fuelops_lock_station(NEW.tenant, NEW.station);
    SELECT * INTO opened FROM fuelops_shift_open
     WHERE tenant = NEW.tenant AND station = NEW.station AND shift_id = NEW.shift_id;
    IF NOT FOUND OR opened.product <> NEW.product
       OR opened.opening_milli <> NEW.opening_milli THEN
        RAISE EXCEPTION 'shift_open_mismatch' USING ERRCODE = 'P0001';
    END IF;
    SELECT COALESCE(SUM(quantity_milli), 0) INTO NEW.ledger_dispensed_milli
      FROM fuelops_stock_movement
     WHERE tenant = NEW.tenant AND station = NEW.station AND product = NEW.product
       AND kind = 'DISPENSE' AND reference = NEW.shift_id;
    expected := floor(((NEW.closing_milli - NEW.opening_milli)::numeric
                       * NEW.rate_paise + 500) / 1000);
    IF expected > 9223372036854775807 THEN
        RAISE EXCEPTION 'amount_out_of_range' USING ERRCODE = 'P0001';
    END IF;
    NEW.expected_paise := expected::bigint;
    RETURN NEW;
END;
$$;

CREATE FUNCTION fuelops_append_only()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'fuelops facts are append-only' USING ERRCODE = 'P0001';
END;
$$;

CREATE TRIGGER fuelops_open_guard BEFORE INSERT ON fuelops_shift_open
    FOR EACH ROW EXECUTE FUNCTION fuelops_guard_open();
CREATE TRIGGER fuelops_movement_guard BEFORE INSERT ON fuelops_stock_movement
    FOR EACH ROW EXECUTE FUNCTION fuelops_guard_movement();
CREATE TRIGGER fuelops_close_guard BEFORE INSERT ON fuelops_shift_close
    FOR EACH ROW EXECUTE FUNCTION fuelops_guard_close();
CREATE TRIGGER fuelops_open_immutable BEFORE UPDATE OR DELETE ON fuelops_shift_open
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
CREATE TRIGGER fuelops_movement_immutable BEFORE UPDATE OR DELETE ON fuelops_stock_movement
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
CREATE TRIGGER fuelops_close_immutable BEFORE UPDATE OR DELETE ON fuelops_shift_close
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
CREATE TRIGGER fuelops_approval_immutable BEFORE UPDATE OR DELETE ON fuelops_shift_approval
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
