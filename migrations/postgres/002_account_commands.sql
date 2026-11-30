BEGIN;
SET LOCAL search_path=webos_ledger,pg_catalog;

CREATE FUNCTION webos_ledger.receipt(o webos_ledger.operations) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog AS $$
 SELECT jsonb_build_object('reference',o.reference,'kind',o.kind,'amount',o.amount::text,
   'description',o.description,'status',o.status,'createdAt',o.created_at,'finishedAt',o.finished_at,'related',o.related)
$$;

CREATE FUNCTION webos_ledger.bound_authority() RETURNS TABLE(origin text,key_thumbprint text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
 SELECT a.origin,a.key_thumbprint FROM webos_identity.authority a
 WHERE EXISTS(SELECT FROM webos_ledger.operations WHERE reference='treasury:issuance' AND kind='issue'
     AND amount=9000000000000000000) AND EXISTS(TABLE webos_ledger.treasury)
$$;

CREATE FUNCTION webos_ledger.accepts_import(digest bytea) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
 SELECT EXISTS(SELECT FROM webos_ledger.legacy_import WHERE source_digest=digest)
$$;

CREATE FUNCTION webos_ledger.statement(actor text, is_operator boolean, treasury_view boolean, page_limit integer,
                                      before_seq bigint, transfers boolean) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    balances jsonb;
    page jsonb;
    continuation bigint;
BEGIN
    IF treasury_view AND NOT is_operator THEN
        RAISE EXCEPTION 'Treasury permission is required.' USING ERRCODE='P4801';
    END IF;
    IF page_limit NOT BETWEEN 1 AND 200 OR before_seq NOT BETWEEN 1 AND 9007199254740991 THEN
        RAISE EXCEPTION 'Invalid statement page.' USING ERRCODE='P4801';
    END IF;
    SELECT jsonb_build_object('available',coalesce(sum(balance-held),0)::text,'balance',coalesce(sum(balance),0)::text,
        'held',coalesce(sum(held),0)::text,'trial',coalesce(sum(balance) FILTER(WHERE bucket='trial'),0)::text,
        'transferable',coalesce(sum(balance-held) FILTER(WHERE bucket='regular'),0)::text)
    INTO balances FROM wallets WHERE subject IS NOT DISTINCT FROM CASE WHEN treasury_view THEN NULL ELSE actor END;

    WITH visible AS (
        SELECT o AS op, o.seq, CASE WHEN treasury_view THEN
            (SELECT sum(CASE WHEN destination='treasury' THEN amount ELSE -amount END)
               FROM movements m WHERE m.operation=o.seq AND (m.source='treasury' OR m.destination='treasury'))
          ELSE CASE o.kind WHEN 'grant' THEN o.amount WHEN 'reversal' THEN o.amount WHEN 'retire' THEN -o.amount
            WHEN 'transfer' THEN CASE WHEN o.subject=actor THEN -o.amount ELSE o.amount END
            WHEN 'hold' THEN CASE WHEN o.status='posted' THEN -o.amount ELSE 0 END ELSE 0 END END AS delta
        FROM operations o WHERE (before_seq IS NULL OR o.seq<before_seq) AND
          ((treasury_view AND EXISTS(SELECT FROM movements m WHERE m.operation=o.seq AND
               (m.source='treasury' OR m.destination='treasury')))
           OR (NOT treasury_view AND (o.subject=actor OR (o.kind='transfer' AND EXISTS
               (SELECT FROM movements m WHERE m.operation=o.seq AND m.destination='regular:'||actor)))))
        ORDER BY o.seq DESC LIMIT page_limit+1
    ), ranked AS (SELECT *,row_number() OVER(ORDER BY seq DESC) AS position FROM visible)
    SELECT coalesce(jsonb_agg(receipt(op) || jsonb_build_object('delta',delta::text,'description',
        CASE WHEN (op).kind='transfer' THEN CASE WHEN delta<0 THEN 'Transfer sent' ELSE 'Transfer received' END
             ELSE (op).description END) ORDER BY seq DESC) FILTER(WHERE position<=page_limit),'[]'::jsonb),
        CASE WHEN count(*)>page_limit THEN max(seq) FILTER(WHERE position=page_limit) END
    INTO page,continuation FROM ranked;
    RETURN balances || jsonb_build_object('treasuryAllowed',is_operator,'entries',page,'nextBefore',continuation)
      || CASE WHEN treasury_view THEN '{"totalSupply":"9000000000000000000"}'::jsonb
              WHEN transfers THEN '{"transferMinimum":"20000"}'::jsonb ELSE '{}'::jsonb END;
END $$;

CREATE FUNCTION webos_ledger.account_command(actor text, session_id uuid, request jsonb, transfers boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE
    op text := request->>'operation';
    fields jsonb := request - ARRAY['resource','operation'];
    operator_ok boolean;
    recipient text;
    ref text;
    raw_amount text;
    quantity bigint;
    original operations%ROWTYPE;
    existing operations%ROWTYPE;
    result operations%ROWTYPE;
    now_s bigint;
    debit text;
    credit text;
    treasury_view boolean;
    page_limit integer;
    before_seq bigint;
BEGIN
    PERFORM 1 FROM webos_identity.registered_session s JOIN webos_identity.account a USING(subject)
        WHERE s.sid=session_id AND a.subject=actor AND NOT a.disabled AND a.generation=s.account_generation
        AND s.deadline>floor(extract(epoch FROM clock_timestamp()))::bigint FOR SHARE OF a,s;
    IF NOT FOUND THEN RAISE EXCEPTION 'Sign in to use Ledger.' USING ERRCODE='P4801'; END IF;
    IF jsonb_typeof(request) IS DISTINCT FROM 'object' OR request->>'resource' IS DISTINCT FROM 'ledger'
       OR op IS NULL OR transfers IS NULL THEN
        RAISE EXCEPTION 'Invalid Ledger request.' USING ERRCODE='P4801';
    END IF;
    SELECT EXISTS(SELECT FROM treasury WHERE operator=actor) INTO operator_ok;
    IF op='statement' THEN
        IF fields-ARRAY['treasury','before','limit']<>'{}' OR
          (fields?'treasury' AND jsonb_typeof(fields->'treasury')<>'boolean') OR
          (fields?'limit' AND (jsonb_typeof(fields->'limit')<>'number' OR fields->>'limit' !~ '^[0-9]{1,3}$')) OR
          (fields?'before' AND fields->'before'<>'null'::jsonb AND (jsonb_typeof(fields->'before')<>'number' OR fields->>'before' !~ '^[0-9]{1,16}$'))
        THEN RAISE EXCEPTION 'Invalid statement page.' USING ERRCODE='P4801'; END IF;
        treasury_view=coalesce((fields->>'treasury')::boolean,false);
        page_limit=coalesce((fields->>'limit')::integer,50);
        before_seq=(fields->>'before')::bigint;
        RETURN webos_ledger.statement(actor,operator_ok,treasury_view,page_limit,before_seq,transfers);
    ELSIF op='recipient' THEN
        IF NOT transfers AND NOT operator_ok THEN
            RAISE EXCEPTION 'Treasury permission is required.' USING ERRCODE='P4801';
        END IF;
        IF fields-'username'<>'{}' OR jsonb_typeof(fields->'username') IS DISTINCT FROM 'string' OR
           length(fields->>'username') NOT BETWEEN 1 AND 64 THEN
            RAISE EXCEPTION 'Enter an account username.' USING ERRCODE='P4801';
        END IF;
        SELECT subject INTO recipient FROM webos_identity.account WHERE username=lower(fields->>'username') AND NOT disabled;
        IF NOT FOUND THEN RAISE EXCEPTION 'No active account has that username.' USING ERRCODE='P4801'; END IF;
        RETURN jsonb_build_object('subject',recipient);
    ELSIF op NOT IN ('grant','reverse','transfer') THEN
        RAISE EXCEPTION 'Ledger operation unavailable.' USING ERRCODE='P4801';
    END IF;

    IF op='transfer' AND NOT transfers THEN RAISE EXCEPTION 'Account transfers are unavailable.' USING ERRCODE='P4801'; END IF;
    IF op<>'transfer' AND NOT operator_ok THEN RAISE EXCEPTION 'Treasury permission is required.' USING ERRCODE='P4801'; END IF;
    IF (op='reverse' AND (fields-'reference'<>'{}' OR NOT fields?'reference')) OR
       (op IN ('transfer','grant') AND (fields-ARRAY['target','amount','reference']<>'{}' OR
           NOT fields ?& ARRAY['target','amount','reference'])) THEN
        RAISE EXCEPTION 'Invalid Ledger request.' USING ERRCODE='P4801';
    END IF;
    IF jsonb_typeof(fields->'reference') IS DISTINCT FROM 'string' OR fields->>'reference' !~ '^[A-Za-z0-9:/._-]{1,180}$' THEN
        RAISE EXCEPTION 'Invalid operation reference.' USING ERRCODE='P4802';
    END IF;
    PERFORM pg_advisory_xact_lock(4833,1);
    now_s=floor(extract(epoch FROM clock_timestamp()))::bigint;
    IF op='reverse' THEN
        ref='reversal:'||(fields->>'reference');
        SELECT * INTO existing FROM operations WHERE reference=ref;
        IF FOUND THEN RETURN receipt(existing); END IF;
        SELECT * INTO original FROM operations WHERE reference=fields->>'reference' AND kind='hold' AND status='posted';
        IF NOT FOUND THEN RAISE EXCEPTION 'Settled charge unavailable.' USING ERRCODE='P4801'; END IF;
        IF EXISTS(SELECT FROM retired WHERE subject=original.subject) THEN
            RAISE EXCEPTION 'This credit account has been retired.' USING ERRCODE='P4801';
        END IF;
        IF (SELECT balance-held FROM wallets WHERE id='treasury')<original.amount THEN
            RAISE EXCEPTION 'Insufficient available credits.' USING ERRCODE='P4801';
        END IF;
        INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at,related)
            VALUES(ref,original.subject,'reversal',original.amount,'Charge reversal','posted',now_s,now_s,original.reference)
            RETURNING * INTO result;
        INSERT INTO movements(operation,source,destination,amount) SELECT result.seq,'treasury',a.wallet,a.amount
            FROM allocations a WHERE a.operation=original.seq ORDER BY a.wallet;
        RETURN receipt(result);
    END IF;
    IF jsonb_typeof(fields->'target') IS DISTINCT FROM 'string'
      OR fields->>'target' !~ '^user:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
      OR jsonb_typeof(fields->'amount') IS DISTINCT FROM 'string' OR fields->>'amount' !~ '^[0-9]{1,19}$' THEN
        RAISE EXCEPTION 'Invalid Ledger request.' USING ERRCODE='P4802';
    END IF;
    recipient=fields->>'target';
    raw_amount=fields->>'amount';
    IF raw_amount::numeric NOT BETWEEN 1 AND 9000000000000000000 THEN
        RAISE EXCEPTION 'Use a positive whole-credit amount.' USING ERRCODE='P4802';
    END IF;
    quantity=raw_amount::bigint;
    IF op='transfer' THEN
        IF recipient=actor THEN RAISE EXCEPTION 'Choose a different account.' USING ERRCODE='P4802'; END IF;
        IF quantity<20000 THEN RAISE EXCEPTION 'The minimum transfer is 20,000 CC.' USING ERRCODE='P4802'; END IF;
        ref='transfer:'||encode(sha256(convert_to(actor||':'||(fields->>'reference'),'UTF8')),'hex');
        debit='regular:'||actor;
    ELSE
        ref='grant:'||(fields->>'reference');
        debit='treasury';
    END IF;
    credit='regular:'||recipient;
    IF op='grant' THEN
        PERFORM 1 FROM webos_identity.account WHERE subject=recipient AND NOT disabled FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'That credit account is unavailable.' USING ERRCODE='P4801'; END IF;
    END IF;
    SELECT * INTO existing FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF existing.amount<>quantity OR existing.kind<>op OR existing.subject<>(CASE WHEN op='transfer' THEN actor ELSE recipient END)
          OR NOT EXISTS(SELECT FROM movements WHERE operation=existing.seq AND destination=credit)
        THEN RAISE EXCEPTION 'This operation reference already describes different work.' USING ERRCODE='P4802'; END IF;
        RETURN receipt(existing);
    END IF;
    PERFORM 1 FROM webos_identity.account WHERE subject=recipient AND NOT disabled FOR SHARE;
    IF NOT FOUND OR EXISTS(SELECT FROM retired WHERE subject=recipient OR (op='transfer' AND subject=actor)) THEN
        RAISE EXCEPTION 'That credit account is unavailable.' USING ERRCODE='P4802';
    END IF;
    IF coalesce((SELECT balance-held FROM wallets WHERE id=debit),0)<quantity THEN
        RAISE EXCEPTION 'Insufficient available credits.' USING ERRCODE='P4802';
    END IF;
    INSERT INTO wallet(id,subject,bucket) VALUES(credit,recipient,'regular') ON CONFLICT(id) DO NOTHING;
    INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at)
      VALUES(ref,CASE WHEN op='transfer' THEN actor ELSE recipient END,op,quantity,
          CASE WHEN op='transfer' THEN 'Account transfer' ELSE 'Treasury grant' END,'posted',now_s,now_s) RETURNING * INTO result;
    INSERT INTO movements(operation,source,destination,amount) VALUES(result.seq,debit,credit,quantity);
    RETURN receipt(result);
END $$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA webos_ledger FROM PUBLIC;
COMMIT;
