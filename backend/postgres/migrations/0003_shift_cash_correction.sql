-- Synthetic append-only cash correction facts. This migration is independent
-- of the optional 0002 read-cursor migration and applies after 0001.
-- Approval and correction share the station lock to serialize their boundary.
CREATE TABLE fuelops_shift_cash_correction (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant text NOT NULL,
    station text NOT NULL,
    shift_id text NOT NULL,
    original_paise bigint NOT NULL CHECK (original_paise >= 0),
    corrected_paise bigint NOT NULL CHECK (
        corrected_paise >= 0 AND corrected_paise <> original_paise
    ),
    reason text NOT NULL CHECK (reason IN ('cash_count_error', 'entry_error')),
    actor text NOT NULL,
    idempotency_key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key),
    FOREIGN KEY (tenant, station, shift_id)
        REFERENCES fuelops_shift_close (tenant, station, shift_id)
);

CREATE FUNCTION fuelops_guard_cash_correction()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    close_collected bigint;
BEGIN
    PERFORM fuelops_lock_station(NEW.tenant, NEW.station);
    SELECT collected_paise INTO close_collected
      FROM fuelops_shift_close
     WHERE tenant = NEW.tenant AND station = NEW.station
       AND shift_id = NEW.shift_id;
    IF NOT FOUND OR close_collected <> NEW.original_paise THEN
        RAISE EXCEPTION 'shift_close_required_or_amount_mismatch' USING ERRCODE = 'P0001';
    END IF;
    IF EXISTS (
        SELECT 1 FROM fuelops_shift_approval
         WHERE tenant = NEW.tenant AND station = NEW.station
           AND shift_id = NEW.shift_id
    ) THEN
        RAISE EXCEPTION 'shift_already_approved' USING ERRCODE = 'P0001';
    END IF;
    IF EXISTS (
        SELECT 1 FROM fuelops_shift_cash_correction
         WHERE tenant = NEW.tenant AND station = NEW.station
           AND shift_id = NEW.shift_id
    ) THEN
        RAISE EXCEPTION 'shift_already_corrected' USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION fuelops_guard_approval_lock()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
BEGIN
    PERFORM fuelops_lock_station(NEW.tenant, NEW.station);
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_cash_correction_guard
    BEFORE INSERT ON fuelops_shift_cash_correction
    FOR EACH ROW EXECUTE FUNCTION fuelops_guard_cash_correction();
CREATE TRIGGER fuelops_approval_station_lock
    BEFORE INSERT ON fuelops_shift_approval
    FOR EACH ROW EXECUTE FUNCTION fuelops_guard_approval_lock();
CREATE TRIGGER fuelops_cash_correction_immutable
    BEFORE UPDATE OR DELETE ON fuelops_shift_cash_correction
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
