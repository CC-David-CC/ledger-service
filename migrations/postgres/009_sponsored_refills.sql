BEGIN;
CREATE TABLE webos_ledger.sponsored_refill (
    operation bigint PRIMARY KEY REFERENCES webos_ledger.operations,
    authorized_by text NOT NULL REFERENCES webos_identity.subject,
    purpose text NOT NULL CHECK (purpose=btrim(purpose) AND length(purpose) BETWEEN 1 AND 160)
);
REVOKE ALL ON webos_ledger.sponsored_refill FROM PUBLIC;

CREATE OR REPLACE FUNCTION webos_ledger.receipt(o webos_ledger.operations) RETURNS jsonb
LANGUAGE sql STABLE SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
 SELECT jsonb_build_object('reference',o.reference,'kind',o.kind,'amount',o.amount::text,
   'description',o.description,'status',o.status,'createdAt',o.created_at,'finishedAt',o.finished_at,'related',o.related)
 || CASE WHEN o.kind='transfer' THEN jsonb_build_object('sender',o.subject,
      'recipient',(SELECT w.subject FROM movements m JOIN wallet w ON w.id=m.destination
                   WHERE m.operation=o.seq AND w.bucket='regular'),
      'fee',o.transfer_fee::text,'totalDebit',(o.amount+o.transfer_fee)::text) ELSE '{}'::jsonb END
 || coalesce((SELECT jsonb_build_object('source','treasury','bucket','trial','beneficiary',o.subject,
           'authorizedBy',r.authorized_by,'purpose',r.purpose) FROM sponsored_refill r WHERE r.operation=o.seq),'{}'::jsonb)
$$;

CREATE FUNCTION webos_ledger.refill_command(actor text, session_id uuid, request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    action text:=request->>'operation'; ref text; recipient text; quantity bigint; at_s bigint;
    detail text; original operations%ROWTYPE;
BEGIN
    PERFORM FROM webos_identity.registered_session s JOIN webos_identity.account a USING(subject)
        JOIN treasury t ON t.operator=a.subject
        WHERE s.sid=session_id AND a.subject=actor AND NOT a.disabled AND a.generation=s.account_generation
        AND s.deadline>floor(extract(epoch FROM clock_timestamp())) FOR SHARE OF s,a,t;
    IF NOT FOUND THEN RAISE EXCEPTION 'An active Treasury operator is required.' USING ERRCODE='P4801'; END IF;
    IF jsonb_typeof(request) IS DISTINCT FROM 'object' OR request->>'resource' IS DISTINCT FROM 'ledger'
       OR action IS NULL OR action NOT IN ('refill','refill-receipt')
       OR jsonb_typeof(request->'reference') IS DISTINCT FROM 'string'
       OR request->>'reference' !~ '^[A-Za-z0-9:/._-]{1,180}$' THEN
        RAISE EXCEPTION 'Invalid refill reference.' USING ERRCODE='P4801';
    END IF;
    ref='refill:'||(request->>'reference');
    IF action='refill-receipt' THEN
        IF request-ARRAY['resource','operation','reference']<>'{}' THEN
            RAISE EXCEPTION 'Invalid refill query.' USING ERRCODE='P4801';
        END IF;
        SELECT * INTO original FROM operations WHERE reference=ref;
        IF FOUND THEN RETURN receipt(original); END IF;
        RETURN '{"status":"unposted"}'::jsonb;
    END IF;
    IF request-ARRAY['resource','operation','reference','target','amount','purpose']<>'{}'
       OR jsonb_typeof(request->'target') IS DISTINCT FROM 'string'
       OR jsonb_typeof(request->'amount') IS DISTINCT FROM 'string'
       OR request->>'amount' !~ '^[0-9]{1,19}$'
       OR jsonb_typeof(request->'purpose') IS DISTINCT FROM 'string' THEN
        RAISE EXCEPTION 'Enter the beneficiary, amount and purpose.' USING ERRCODE='P4801';
    END IF;
    recipient=request->>'target'; detail=request->>'purpose';
    IF length(detail) NOT BETWEEN 1 AND 160 OR detail<>btrim(detail) OR detail ~ '[[:cntrl:]]'
       OR recipient !~ '^user:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
       OR (request->>'amount')::numeric NOT BETWEEN 1 AND 9000000000000000000 THEN
        RAISE EXCEPTION 'Enter a valid beneficiary, whole-credit amount and refill purpose.' USING ERRCODE='P4801';
    END IF;
    quantity=(request->>'amount')::bigint;
    PERFORM pg_advisory_xact_lock(4833,1);
    SELECT * INTO original FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF (original.subject,original.kind,original.amount) IS DISTINCT FROM (recipient,'grant'::text,quantity)
           OR NOT EXISTS(SELECT FROM sponsored_refill WHERE operation=original.seq AND authorized_by=actor AND purpose=detail) THEN
            RAISE EXCEPTION 'This refill reference already describes different work.' USING ERRCODE='P4801';
        END IF;
        RETURN receipt(original);
    END IF;
    PERFORM FROM webos_identity.account WHERE subject=recipient AND NOT disabled FOR SHARE;
    IF NOT FOUND OR EXISTS(SELECT FROM retired WHERE subject=recipient) THEN
        RAISE EXCEPTION 'That credit account is unavailable.' USING ERRCODE='P4804';
    END IF;
    IF NOT EXISTS(SELECT FROM wallets WHERE id='treasury' AND balance-held>=quantity) THEN
        RAISE EXCEPTION 'Insufficient available Treasury credits.' USING ERRCODE='P4803';
    END IF;
    at_s=floor(extract(epoch FROM clock_timestamp()));
    INSERT INTO wallet(id,subject,bucket) VALUES('trial:'||recipient,recipient,'trial') ON CONFLICT(id) DO NOTHING;
    INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at)
      VALUES(ref,recipient,'grant',quantity,'Sponsored refill','posted',at_s,at_s) RETURNING * INTO original;
    INSERT INTO movements(operation,source,destination,amount) VALUES(original.seq,'treasury','trial:'||recipient,quantity);
    INSERT INTO sponsored_refill(operation,authorized_by,purpose) VALUES(original.seq,actor,detail);
    RETURN receipt(original);
END $$;
REVOKE ALL ON FUNCTION webos_ledger.refill_command(text,uuid,jsonb) FROM PUBLIC;
COMMIT;
