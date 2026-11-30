BEGIN;

-- All monetary writers acquire the same lock before reading spendable funds.
-- The two hold routines are private to the owning service functions.
CREATE FUNCTION webos_ledger.reserve_charge(ref text, actor text, price bigint, label text)
RETURNS jsonb LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    charge operations%ROWTYPE;
    funds record;
    remaining bigint := price;
    portion bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(4833,1);
    SELECT * INTO charge FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF (charge.subject,charge.kind,charge.amount,charge.description)
           IS DISTINCT FROM (actor,'hold'::text,price,label) THEN
            RAISE EXCEPTION 'This credit reference already has different details.' USING ERRCODE='P4801';
        END IF;
        RETURN receipt(charge);
    END IF;
    IF EXISTS (SELECT FROM retired WHERE subject=actor) THEN
        RAISE EXCEPTION 'This credit account has been retired.' USING ERRCODE='P4804';
    END IF;
    INSERT INTO operations(reference,subject,kind,amount,description,status,created_at)
      VALUES(ref,actor,'hold',price,label,'held',floor(extract(epoch FROM clock_timestamp())))
      RETURNING * INTO charge;
    FOR funds IN SELECT id,balance-held AS available FROM wallets
                 WHERE subject=actor AND balance>held ORDER BY bucket='trial' DESC LOOP
        portion := least(remaining,funds.available);
        INSERT INTO allocations(operation,wallet,amount) VALUES(charge.seq,funds.id,portion);
        remaining := remaining-portion;
        EXIT WHEN remaining=0;
    END LOOP;
    IF remaining<>0 THEN
        RAISE EXCEPTION 'Insufficient available credits.' USING ERRCODE='P4803';
    END IF;
    RETURN receipt(charge);
END $$;

CREATE FUNCTION webos_ledger.finish_charge(ref text, actor text, desired text)
RETURNS jsonb LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    charge operations%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock(4833,1);
    SELECT * INTO charge FROM operations WHERE reference=ref;
    IF NOT FOUND OR (charge.subject,charge.kind) IS DISTINCT FROM (actor,'hold'::text) THEN
        RAISE EXCEPTION 'Credit hold unavailable.' USING ERRCODE='P4801';
    END IF;
    IF charge.status=desired THEN RETURN receipt(charge); END IF;
    IF charge.status<>'held' THEN
        RAISE EXCEPTION 'This credit hold is already closed.' USING ERRCODE='P4801';
    END IF;
    IF desired='posted' THEN
        INSERT INTO movements(operation,source,destination,amount)
          SELECT operation,wallet,'treasury',amount FROM allocations WHERE operation=charge.seq;
    END IF;
    UPDATE operations SET status=desired,finished_at=floor(extract(epoch FROM clock_timestamp()))
      WHERE seq=charge.seq RETURNING * INTO charge;
    RETURN receipt(charge);
END $$;

CREATE FUNCTION webos_ledger.compute_available(actor text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
    SELECT coalesce(sum(balance-held),0)::text FROM wallets WHERE subject=actor
$$;

-- A worker may reconcile an accepted job after logout, suspension or retirement.
-- It can open a new hold only for an enabled registered account. Existing
-- compute_requests persist the UUID, owner, price and kind before calling here.
CREATE FUNCTION webos_ledger.compute_charge(action text, job uuid, actor text, price bigint, label text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    ref text := 'gpu:'||job::text;
    eligible boolean;
BEGIN
    IF job IS NULL OR job::text !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
      OR actor IS NULL THEN
        RAISE EXCEPTION 'Invalid compute request.' USING ERRCODE='P4801';
    END IF;
    IF action='reserve' THEN
        IF price IS DISTINCT FROM 1 OR label IS NULL OR label NOT IN ('GPU image request','GPU LLM request') THEN
            RAISE EXCEPTION 'Invalid compute price or service.' USING ERRCODE='P4801';
        END IF;
        SELECT NOT disabled INTO eligible FROM webos_identity.account WHERE subject=actor FOR SHARE;
        PERFORM pg_advisory_xact_lock(4833,1);
        IF eligible IS DISTINCT FROM TRUE AND NOT EXISTS(SELECT FROM operations WHERE reference=ref AND subject=actor) THEN
            RAISE EXCEPTION 'This credit account is unavailable.' USING ERRCODE='P4804';
        END IF;
        RETURN reserve_charge(ref,actor,price,label);
    ELSIF action IN ('settle','release') AND price IS NULL AND label IS NULL THEN
        RETURN finish_charge(ref,actor,CASE action WHEN 'settle' THEN 'posted' ELSE 'released' END);
    END IF;
    RAISE EXCEPTION 'Invalid compute charge command.' USING ERRCODE='P4801';
END $$;

REVOKE ALL ON FUNCTION webos_ledger.reserve_charge(text,text,bigint,text),
    webos_ledger.finish_charge(text,text,text),webos_ledger.compute_available(text),
    webos_ledger.compute_charge(text,uuid,text,bigint,text) FROM PUBLIC;
COMMIT;
