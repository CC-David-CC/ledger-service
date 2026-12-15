BEGIN;
SET LOCAL lock_timeout='4s';
CREATE TABLE webos_ledger.signup_entitlement (
    subject text PRIMARY KEY REFERENCES webos_identity.subject,
    amount bigint NOT NULL CHECK (amount IN (10000,100000))
);
REVOKE ALL ON webos_ledger.signup_entitlement FROM PUBLIC;

CREATE OR REPLACE FUNCTION webos_ledger.signup_credit(actor text) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    ref text := 'signup:'||actor;
    op operations%ROWTYPE;
    at_s bigint;
    grant_amount bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(4833,1);
    -- Only Accounts can bind an enrollment to the higher offer.
    -- Legacy and already-pending signups retain their original amount.
    SELECT coalesce((SELECT e.amount FROM webos_ledger.signup_entitlement e
                     WHERE e.subject=actor),10000::bigint) INTO grant_amount;
    SELECT * INTO op FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF (op.subject,op.kind,op.amount,op.description,op.status) IS DISTINCT FROM
           (actor,'grant'::text,grant_amount::bigint,'Signup grant'::text,'posted'::text)
           OR NOT EXISTS(SELECT FROM movements WHERE operation=op.seq AND destination='trial:'||actor
                         AND source='treasury' AND amount=grant_amount) THEN
            RAISE EXCEPTION 'Conflicting signup receipt' USING ERRCODE='P4801';
        END IF;
        RETURN receipt(op);
    END IF;
    IF EXISTS(SELECT FROM retired WHERE subject=actor) THEN
        RAISE EXCEPTION 'This credit account has been retired.' USING ERRCODE='P4804';
    END IF;
    IF NOT EXISTS(SELECT FROM wallets WHERE id='treasury' AND balance-held>=grant_amount) THEN
        RAISE EXCEPTION 'Insufficient available treasury credits.' USING ERRCODE='P4803';
    END IF;
    at_s := floor(extract(epoch FROM clock_timestamp()));
    INSERT INTO wallet(id,subject,bucket) VALUES('trial:'||actor,actor,'trial') ON CONFLICT(id) DO NOTHING;
    INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at)
        VALUES(ref,actor,'grant',grant_amount,'Signup grant','posted',at_s,at_s) RETURNING * INTO op;
    INSERT INTO movements(operation,source,destination,amount) VALUES(op.seq,'treasury','trial:'||actor,grant_amount);
    RETURN receipt(op);
END $$;
COMMIT;
