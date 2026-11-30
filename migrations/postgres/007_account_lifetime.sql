BEGIN;

-- These two operations are private to the Accounts policy. An issuer or a
-- renewal worker cannot choose a grant, its destination wallet or its amount.
CREATE FUNCTION webos_ledger.signup_credit(actor text) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    ref text := 'signup:'||actor;
    op operations%ROWTYPE;
    at_s bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(4833,1);
    SELECT * INTO op FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF (op.subject,op.kind,op.amount,op.description,op.status) IS DISTINCT FROM
           (actor,'grant'::text,10000::bigint,'Signup grant'::text,'posted'::text)
           OR NOT EXISTS(SELECT FROM movements WHERE operation=op.seq AND destination='trial:'||actor
                         AND source='treasury' AND amount=10000) THEN
            RAISE EXCEPTION 'Conflicting signup receipt' USING ERRCODE='P4801';
        END IF;
        RETURN receipt(op);
    END IF;
    IF EXISTS(SELECT FROM retired WHERE subject=actor) THEN
        RAISE EXCEPTION 'This credit account has been retired.' USING ERRCODE='P4804';
    END IF;
    IF NOT EXISTS(SELECT FROM wallets WHERE id='treasury' AND balance-held>=10000) THEN
        RAISE EXCEPTION 'Insufficient available treasury credits.' USING ERRCODE='P4803';
    END IF;
    at_s := floor(extract(epoch FROM clock_timestamp()));
    INSERT INTO wallet(id,subject,bucket) VALUES('trial:'||actor,actor,'trial') ON CONFLICT(id) DO NOTHING;
    INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at)
        VALUES(ref,actor,'grant',10000,'Signup grant','posted',at_s,at_s) RETURNING * INTO op;
    INSERT INTO movements(operation,source,destination,amount) VALUES(op.seq,'treasury','trial:'||actor,10000);
    RETURN receipt(op);
END $$;

CREATE FUNCTION webos_ledger.renew_or_retire(actor text, due bigint) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    ref text := 'renewal:'||actor||':'||due;
    op operations%ROWTYPE;
    leftover bigint;
    at_s bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(4833,1);
    SELECT * INTO op FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF (op.subject,op.kind,op.status,op.amount) IS DISTINCT FROM (actor,'hold'::text,'posted'::text,200::bigint) THEN
            RAISE EXCEPTION 'Unconfirmed renewal outcome.' USING ERRCODE='P4801';
        END IF;
        RETURN receipt(op);
    END IF;
    SELECT * INTO op FROM operations WHERE reference='retire:'||actor;
    IF FOUND THEN RETURN receipt(op); END IF;
    BEGIN
        PERFORM reserve_charge(ref,actor,200,'Four-hour renewal');
        RETURN finish_charge(ref,actor,'posted');
    EXCEPTION WHEN SQLSTATE 'P4803' THEN
        IF EXISTS(SELECT FROM wallets WHERE subject=actor AND held>0) THEN
            RAISE EXCEPTION 'A credit hold is still awaiting resolution.' USING ERRCODE='P4805';
        END IF;
    END;
    SELECT coalesce(sum(balance),0) INTO leftover FROM wallets WHERE subject=actor AND bucket='trial';
    at_s := floor(extract(epoch FROM clock_timestamp()));
    INSERT INTO retired(subject,retired_at) VALUES(actor,at_s);
    INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at)
        VALUES('retire:'||actor,actor,'retire',leftover,'Unused trial credits returned','posted',at_s,at_s)
        RETURNING * INTO op;
    IF leftover>0 THEN
        INSERT INTO movements(operation,source,destination,amount) VALUES(op.seq,'trial:'||actor,'treasury',leftover);
    END IF;
    RETURN receipt(op);
END $$;

REVOKE ALL ON FUNCTION webos_ledger.signup_credit(text),webos_ledger.renew_or_retire(text,bigint) FROM PUBLIC;
COMMIT;
