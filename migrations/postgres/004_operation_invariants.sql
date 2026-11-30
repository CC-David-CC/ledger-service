BEGIN;
-- Each operation owns its movement legs. A settled hold and its reversal must use
-- the exact wallets and amounts allocated to that hold.
CREATE FUNCTION webos_ledger.check_operation(op_id bigint) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    op operations%ROWTYPE;
    charged operations%ROWTYPE;
    legs bigint;
    moved numeric;
    valid boolean;
BEGIN
    SELECT * INTO op FROM operations WHERE seq=op_id;
    IF NOT FOUND THEN RETURN; END IF;
    SELECT count(*),coalesce(sum(m.amount),0),coalesce(bool_and(CASE op.kind
        WHEN 'issue' THEN m.source IS NULL AND m.destination='treasury'
        WHEN 'grant' THEN m.source='treasury' AND dest.subject=op.subject
        WHEN 'transfer' THEN src.subject=op.subject AND src.bucket='regular' AND dest.bucket='regular' AND dest.subject<>op.subject
        WHEN 'hold' THEN src.subject=op.subject AND m.destination='treasury'
        WHEN 'reversal' THEN m.source='treasury' AND dest.subject=op.subject
        WHEN 'retire' THEN src.subject=op.subject AND src.bucket='trial' AND m.destination='treasury' END IS TRUE),true)
      INTO legs,moved,valid FROM movements m LEFT JOIN wallet src ON src.id=m.source
      JOIN wallet dest ON dest.id=m.destination WHERE m.operation=op_id;
    IF NOT valid OR (op.kind IN ('issue','grant','transfer') AND (legs<>1 OR moved<>op.amount))
      OR (op.kind='retire' AND (legs<>(CASE WHEN op.amount=0 THEN 0 ELSE 1 END) OR moved<>op.amount
          OR NOT EXISTS(SELECT FROM retired WHERE subject=op.subject)))
      OR (op.kind<>'hold' AND EXISTS(SELECT FROM allocations WHERE operation=op_id)) THEN
        RAISE EXCEPTION 'Inconsistent credit operation legs' USING ERRCODE='23514';
    END IF;
    IF op.kind='hold' THEN
        IF op.amount<>(SELECT coalesce(sum(amount),0) FROM allocations WHERE operation=op_id)
          OR EXISTS(SELECT FROM allocations a JOIN wallet w ON w.id=a.wallet WHERE a.operation=op_id
                    AND w.subject IS DISTINCT FROM op.subject)
          OR (op.status<>'posted' AND legs<>0) THEN
            RAISE EXCEPTION 'Inconsistent credit hold' USING ERRCODE='23514';
        END IF;
        IF op.status<>'posted' THEN RETURN; END IF;
        charged=op;
    ELSIF op.kind='reversal' THEN
        SELECT * INTO charged FROM operations WHERE reference=op.related;
        IF NOT FOUND OR charged.kind<>'hold' OR charged.status<>'posted' OR charged.amount<>op.amount
          OR charged.subject IS DISTINCT FROM op.subject THEN
            RAISE EXCEPTION 'Inconsistent credit reversal' USING ERRCODE='23514';
        END IF;
    ELSE RETURN;
    END IF;
    IF EXISTS(
        WITH expected AS (SELECT wallet,amount FROM allocations WHERE operation=charged.seq),
        actual AS (SELECT CASE WHEN op.kind='hold' THEN source ELSE destination END AS wallet,amount
                     FROM movements WHERE operation=op_id)
        (TABLE expected EXCEPT ALL TABLE actual) UNION ALL (TABLE actual EXCEPT ALL TABLE expected)
    ) THEN RAISE EXCEPTION 'Credit legs differ from the original wallet allocation' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION webos_ledger.check_changed_operation() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    previous bigint;
    current_id bigint;
BEGIN
    IF TG_TABLE_NAME='operations' THEN
        IF TG_OP<>'INSERT' THEN previous=OLD.seq; END IF;
        IF TG_OP<>'DELETE' THEN current_id=NEW.seq; END IF;
    ELSE
        IF TG_OP<>'INSERT' THEN previous=OLD.operation; END IF;
        IF TG_OP<>'DELETE' THEN current_id=NEW.operation; END IF;
    END IF;
    IF previous IS NOT NULL AND previous IS DISTINCT FROM current_id THEN PERFORM check_operation(previous); END IF;
    IF current_id IS NOT NULL THEN PERFORM check_operation(current_id); END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER operation_legs AFTER INSERT OR UPDATE OR DELETE ON webos_ledger.operations
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION webos_ledger.check_changed_operation();
CREATE CONSTRAINT TRIGGER paired_legs AFTER INSERT OR UPDATE OR DELETE ON webos_ledger.movements
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION webos_ledger.check_changed_operation();
CREATE CONSTRAINT TRIGGER allocated_legs AFTER INSERT OR UPDATE OR DELETE ON webos_ledger.allocations
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION webos_ledger.check_changed_operation();
SELECT webos_ledger.check_operation(seq) FROM webos_ledger.operations;
REVOKE ALL ON FUNCTION webos_ledger.check_operation(bigint),webos_ledger.check_changed_operation() FROM PUBLIC;
COMMIT;
