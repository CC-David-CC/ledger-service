BEGIN;
CREATE SCHEMA webos_ledger;
REVOKE ALL ON SCHEMA webos_ledger FROM PUBLIC;

CREATE TABLE webos_ledger.treasury (
    singleton smallint PRIMARY KEY CHECK (singleton=1),
    operator text NOT NULL REFERENCES webos_identity.subject
);
CREATE TABLE webos_ledger.wallet (
    id text PRIMARY KEY,
    subject text REFERENCES webos_identity.subject,
    bucket text NOT NULL,
    UNIQUE NULLS NOT DISTINCT (subject,bucket),
    CHECK ((subject IS NULL AND bucket='treasury' AND id='treasury') OR
           (subject IS NOT NULL AND bucket IN ('trial','regular') AND id=bucket||':'||subject))
);
CREATE TABLE webos_ledger.retired (
    subject text PRIMARY KEY REFERENCES webos_identity.subject,
    retired_at bigint NOT NULL
);
CREATE TABLE webos_ledger.operations (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reference text NOT NULL UNIQUE,
    subject text REFERENCES webos_identity.subject,
    kind text NOT NULL CHECK (kind IN ('issue','grant','hold','reversal','retire','transfer')),
    amount bigint NOT NULL CHECK (amount BETWEEN 0 AND 9000000000000000000),
    description text NOT NULL,
    status text NOT NULL CHECK (status IN ('held','posted','released')),
    created_at bigint NOT NULL,
    finished_at bigint,
    related text UNIQUE REFERENCES webos_ledger.operations(reference) DEFERRABLE INITIALLY DEFERRED,
    CHECK ((status='held') = (finished_at IS NULL)),
    CHECK ((kind='issue') = (subject IS NULL)),
    CHECK (kind='hold' OR status='posted'),
    CHECK ((kind='reversal') = (related IS NOT NULL)),
    CHECK (kind<>'issue' OR (reference='treasury:issuance' AND amount=9000000000000000000))
);
CREATE INDEX operations_subject ON webos_ledger.operations(subject,seq);
CREATE TABLE webos_ledger.movements (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    operation bigint NOT NULL REFERENCES webos_ledger.operations,
    source text REFERENCES webos_ledger.wallet,
    destination text NOT NULL REFERENCES webos_ledger.wallet,
    amount bigint NOT NULL CHECK (amount BETWEEN 1 AND 9000000000000000000),
    CHECK (source IS DISTINCT FROM destination),
    CHECK (source IS NOT NULL OR (destination='treasury' AND amount=9000000000000000000))
);
CREATE UNIQUE INDEX one_issuance ON webos_ledger.movements((1)) WHERE source IS NULL;
CREATE INDEX movement_operation ON webos_ledger.movements(operation);
CREATE INDEX movement_source ON webos_ledger.movements(source);
CREATE INDEX movement_destination ON webos_ledger.movements(destination,operation);
CREATE TABLE webos_ledger.allocations (
    operation bigint REFERENCES webos_ledger.operations,
    wallet text REFERENCES webos_ledger.wallet,
    amount bigint NOT NULL CHECK (amount BETWEEN 1 AND 9000000000000000000),
    PRIMARY KEY (operation,wallet)
);
CREATE INDEX allocation_wallet ON webos_ledger.allocations(wallet);

-- Aggregate each independent set before combining them at the wallet.
CREATE VIEW webos_ledger.wallets AS
SELECT w.id,w.subject,w.bucket,coalesce(b.balance,0)::bigint AS balance,coalesce(h.held,0)::bigint AS held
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
) h USING(id);

CREATE TABLE webos_ledger.legacy_import (
    singleton boolean PRIMARY KEY CHECK(singleton),
    source_digest bytea NOT NULL CHECK(octet_length(source_digest)=32),
    accepted_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
COMMIT;
