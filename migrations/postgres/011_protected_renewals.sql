BEGIN;

-- A promised renewal is paid from the beneficiary's own trial wallet when due.
-- Keep the promise and each actual charge separately so service holds,
-- protected funds and posted renewals can be reconciled independently.
CREATE TABLE webos_ledger.protected_term (
    subject text PRIMARY KEY REFERENCES webos_identity.subject,
    first_due bigint NOT NULL CHECK (first_due>=0),
    additional_periods integer NOT NULL CHECK (additional_periods BETWEEN 0 AND 50)
);
CREATE TABLE webos_ledger.protected_renewal (
    subject text REFERENCES webos_ledger.protected_term,
    due bigint CHECK (due>=0),
    reference text GENERATED ALWAYS AS ('renewal:'||subject||':'||due::text) STORED,
    PRIMARY KEY (subject,due),
    FOREIGN KEY (reference) REFERENCES webos_ledger.operations(reference) DEFERRABLE INITIALLY DEFERRED
);
CREATE VIEW webos_ledger.renewal_reserve AS
SELECT t.subject,t.first_due,t.additional_periods,
       t.additional_periods-count(r.due) AS remaining,
       (t.additional_periods-count(r.due))*200 AS protected
FROM webos_ledger.protected_term t LEFT JOIN webos_ledger.protected_renewal r USING(subject)
GROUP BY t.subject;

CREATE OR REPLACE VIEW webos_ledger.wallets AS
SELECT w.id,w.subject,w.bucket,coalesce(b.balance,0)::bigint AS balance,
       (coalesce(h.held,0)+coalesce(r.protected,0))::bigint AS held
FROM webos_ledger.wallet w
LEFT JOIN (
    SELECT id,sum(delta) AS balance FROM (
        SELECT destination AS id,amount AS delta FROM webos_ledger.movements
        UNION ALL SELECT source,-amount FROM webos_ledger.movements WHERE source IS NOT NULL
    ) legs GROUP BY id
) b USING(id)
LEFT JOIN (
    SELECT a.wallet AS id,sum(a.amount) AS held FROM webos_ledger.allocations a
    JOIN webos_ledger.operations o ON o.seq=a.operation AND o.status='held' GROUP BY a.wallet
) h USING(id)
LEFT JOIN webos_ledger.renewal_reserve r ON r.subject=w.subject AND w.bucket='trial';

ALTER FUNCTION webos_ledger.statement(text,boolean,boolean,integer,bigint,boolean) RENAME TO statement_with_transfer_fees;
CREATE FUNCTION webos_ledger.statement(actor text,is_operator boolean,treasury_view boolean,page_limit integer,
    before_seq bigint,transfers boolean) RETURNS jsonb
LANGUAGE sql STABLE SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
    SELECT statement_with_transfer_fees(actor,is_operator,treasury_view,page_limit,before_seq,transfers)
      || coalesce((SELECT jsonb_build_object('protectedForRenewal',r.protected::text,'coveredRenewals',r.remaining,
                      'guaranteedUntil',r.first_due+14400*r.additional_periods)
                   FROM renewal_reserve r WHERE NOT treasury_view AND r.subject=actor),'{}'::jsonb)
$$;
REVOKE ALL ON FUNCTION webos_ledger.statement(text,boolean,boolean,integer,bigint,boolean) FROM PUBLIC;

CREATE FUNCTION webos_ledger.protect_signup(actor text,first_due bigint,total_periods integer) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
BEGIN
    IF total_periods IS NULL OR total_periods NOT BETWEEN 1 AND 51 OR first_due IS NULL OR first_due<0 THEN
        RAISE EXCEPTION 'Invalid introductory term.' USING ERRCODE='P4801';
    END IF;
    PERFORM pg_advisory_xact_lock(4833,1);
    PERFORM signup_credit(actor);
    INSERT INTO protected_term VALUES(actor,first_due,total_periods-1) ON CONFLICT DO NOTHING;
    IF NOT EXISTS(SELECT FROM protected_term t WHERE t.subject=actor AND t.first_due=protect_signup.first_due
                  AND t.additional_periods=total_periods-1) OR EXISTS(SELECT FROM wallets WHERE id='trial:'||actor AND held>balance) THEN
        RAISE EXCEPTION 'The introductory renewal terms could not be reconciled.' USING ERRCODE='P4801';
    END IF;
END $$;

CREATE FUNCTION webos_ledger.pay_renewal(actor text,due_at bigint) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
DECLARE ref text:='renewal:'||actor||':'||due_at; op operations%ROWTYPE; result jsonb; claimed boolean;
BEGIN
    PERFORM pg_advisory_xact_lock(4833,1);
    SELECT * INTO op FROM operations WHERE reference=ref;
    IF FOUND THEN
        IF (op.subject,op.kind,op.status,op.amount) IS DISTINCT FROM (actor,'hold'::text,'posted'::text,200::bigint) THEN
            RAISE EXCEPTION 'Unconfirmed renewal outcome.' USING ERRCODE='P4801';
        END IF;
        RETURN receipt(op);
    END IF;
    -- The caller supplies the locked lifetime record's actual due instant.
    -- Releasing one protected allowance and posting the renewal are atomic.
    INSERT INTO protected_renewal(subject,due)
      SELECT subject,due_at FROM renewal_reserve WHERE subject=actor AND first_due<=due_at AND remaining>0;
    claimed=FOUND;
    PERFORM reserve_charge(ref,actor,200,'Four-hour renewal');
    result=finish_charge(ref,actor,'posted');
    IF claimed AND NOT EXISTS(SELECT FROM operations o JOIN allocations a ON a.operation=o.seq
        WHERE o.reference=ref AND a.wallet='trial:'||actor AND a.amount=200) THEN
        RAISE EXCEPTION 'The protected renewal used the wrong wallet.' USING ERRCODE='P4801';
    END IF;
    RETURN result;
END $$;

-- Preserve the pre-existing entry point used by earlier Accounts deployments.
ALTER FUNCTION webos_ledger.renew_or_retire(text,bigint) RENAME TO close_unfunded_or_renew;
CREATE FUNCTION webos_ledger.renew_or_retire(actor text,due bigint) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,webos_ledger,pg_temp AS $$
BEGIN
    IF EXISTS(SELECT FROM renewal_reserve WHERE subject=actor AND remaining>0) THEN
        RETURN pay_renewal(actor,due);
    END IF;
    RETURN close_unfunded_or_renew(actor,due);
END $$;

REVOKE ALL ON webos_ledger.protected_term,webos_ledger.protected_renewal,webos_ledger.renewal_reserve FROM PUBLIC;
REVOKE ALL ON FUNCTION webos_ledger.protect_signup(text,bigint,integer),webos_ledger.pay_renewal(text,bigint),
    webos_ledger.renew_or_retire(text,bigint) FROM PUBLIC;
COMMIT;
