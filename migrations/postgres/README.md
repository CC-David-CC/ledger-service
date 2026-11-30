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

Run the importer on the server inside a transaction owned by the migration operator. During a committed cutover, stop all writers including charging and renewal jobs and keep the compatible checkpoint. The library accepts an already open SQLite transaction and an already open PostgreSQL transaction. Installing this schema grants no runtime privileges.
