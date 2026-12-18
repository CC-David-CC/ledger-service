-- Accept the new enrollment amount before installing Accounts 019.
-- No change to existing offers, enrollments, wallets or receipts.
BEGIN;
SET LOCAL lock_timeout='4s';
ALTER TABLE webos_ledger.signup_entitlement
    DROP CONSTRAINT signup_entitlement_amount_check,
    ADD CONSTRAINT signup_entitlement_amount_check
        CHECK (amount IN (10000,100000,10000000));
COMMIT;
