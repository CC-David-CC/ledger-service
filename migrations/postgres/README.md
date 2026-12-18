# Treasury and wallet history

The migration reads the six legacy relations at one SQLite snapshot and binds them to the PostgreSQL issuer origin and public key thumbprint. Only the migration owner can import. The receipt includes a digest of the complete input. An identical retry acknowledges the original acceptance. A different input fails. Sequence allocation resumes beyond imported operation and movement IDs. Historical account subjects reserve an immutable identifier without creating an account or granting authority.

| Relation | Candidate keys and dependencies |
| --- | --- |
| treasury | The singleton determines the operator. |
| wallet | The ID and the pair (subject, bucket) each identify a wallet. There is one treasury wallet with a null subject. |
| retired | The immutable subject determines retirement time. |
| operations | Sequence number and reference each determine the decision, amount, description, dates and state. An original charge permits at most one reversal. |
| movements | A movement ID determines one operation and its specific source, destination and amount. Keeping both ends on this row preserves the original pairing. |
| allocations | The operation and wallet together determine the amount reserved from that wallet. An operation can use several wallets. Its movements and allocations are independent collections. |

The SQL wallets view calculates balances by summing the incoming and outgoing legs. Held credits come from allocations attached to an open hold. The view totals each collection separately before joining by wallet. The importer compares its result to the independently stored SQLite totals, including empty wallets, and reconstructs every other legacy row. It requires a single issuance and exactly 9,000,000,000,000,000,000 credits in circulation.

Run the importer on the server inside a transaction owned by the migration operator. During a committed cutover, stop all writers including charging and renewal jobs and keep the compatible checkpoint. The library accepts an already open SQLite transaction and an already open PostgreSQL transaction. The first migration grants no runtime privileges. Apply 002 and the parameterized 003 grant to enable the account command role. This role can verify issuer binding and acceptance of a snapshot and execute signed account commands. Direct table access belongs to the migration owner. The account command checks the current session generation, deadline, suspension, operator and recipient in PostgreSQL. It holds the session and account locks through posting and serializes financial decisions sharing a reference or spending the same funds.

Run `migrate_credits.py rehearse` and then `migrate_credits.py commit` against the stopped volume with `--state-root`, `--issuer-dir` and `--migration-service`. Preserve the private source checkpoint. On the paired gateway volume run `activate_gateway.py --state-root ROOT --issuer-dir ISSUER --ledger-service SERVICE`. It checks the original digest and issuer binding, archives the SQLite directory and atomically records PostgreSQL in the private gateway marker. Restart with `--postgres-ledger-service SERVICE` and the existing Ledger feature flags. Treasury and customer statements, recipient lookup, grants, transfers and reversals use that service. Background compute charges and credit renewal still require their worker migration.

Migration 004 checks the combination of operation, movement and wallet. Each settled hold charges its original allocation. A reversal pays those exact wallets back. A released or pending hold cannot post a movement. The database defers these checks to transaction end so a command can insert its receipt and movement together.

The paid compute queue uses a dedicated database login. Apply
`005_compute_charges.sql` as the schema owner, then run `006_compute_role.psql`
with the psql variable `compute_role` naming that login. The worker can read
available credits and reconcile one-credit image or text requests using the
queue's existing UUIDs. Reserve allocates trial credits first. Settlement posts
those allocations to the treasury. Release frees them. Retrying a completed
transition returns its original receipt. The foreground Ledger service and the
compute worker require separate connection profiles to the same database.

Accounts can call the schema-owner routines in `007_account_lifetime.sql` through
its scoped policy functions. The signup reference identifies the single trial
grant for an immutable subject. The renewal reference identifies one due period.
On exhaustion, the retirement operation returns unused trial credits while
preserving regular-wallet history. The existing allocation and movement relations
retain their original candidate keys and reconstruct each decision's exact legs.

Migration 008 records the fee accepted for each transfer. Existing payments receive a zero fee. A new payment has one regular-wallet principal movement and one movement to the Treasury, under the same locked operation. Deferred checks reconcile the amount, source, destination and fee at commit. The importer recovers accepted fees from a SQLite snapshot's actual Treasury movements. Install migration 008 before importing a snapshot with paid transfers.

Migrations 009 and 010 add sponsored refills to the Treasury operator's signed Ledger session. A refill moves the stated amount from the Treasury to one person's trial wallet. The receipt identifies the operator, beneficiary and purpose. Reusing the reference returns the original receipt when the details match. Another refill takes a new reference. A recipient's paid-through time advances when a renewal posts. The importer restores the author and purpose alongside each sponsored movement and preserves the accepted digest of an older six-table snapshot.

Migration 011 reserves trial funds for introductory periods published in Accounts. Ledger shows the reserve separately from pending service holds, includes it in total held funds, and excludes it from spendable funds. Each covered four-hour renewal releases and spends 200 trial CC in one transaction. Its reference identifies the person and the original due time so the timer and a recovering user's confirmation can reopen the same receipt.

### Enrollment amounts

Install 012 before Accounts 018. The private enrollment table records the amount accepted at registration. A subject without an entry retains the historical 10,000 CC grant, including a pending signup or a retry of an existing receipt. Applying this migration does not move funds. Renewals, transfer prices and the initial supply are unchanged.

Install 013 before Accounts 019. This adds 10,000,000 CC to the allowed enrollment amounts. Install the matching Ledger gateway before the Treasury operator reviews the replacement offer. Only a signed publication changes future signups. Earlier 10,000 and 100,000 CC enrollments keep their amounts. Retain the larger amount in the constraint even if an older offer is published again.
