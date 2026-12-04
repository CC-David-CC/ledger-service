# WebOS Ledger service

Ledger stores fixed-supply whole-credit movements and compute reservations. The Treasury has its own system wallet with a one-time issuance of 9,000,000,000,000,000,000 credits. Its operator is the immutable verified account subject. SQLite stores the balances as signed 64-bit integers. The API returns them to the browser as strings of digits.

Run the service tests with `PYTHONPATH=src python3 -B -m unittest discover -s tests`. For a new isolated installation, initialize the Treasury explicitly with `python3 -m webos_ledger DIRECTORY initialize --accounts-db ISSUER_DB --owner-subject OWNER_ID`. Initialize the owner in the same issuer first. The initializer verifies the enabled dflanag3 account. Repeating the command with the same subject returns the original issuance. The runtime opens only an initialized private database.

Set `WEBOS_LEDGER_TRANSFERS=1` to enable account transfers. Apply PostgreSQL migration 008 before enabling the new price. A sender can pay any positive whole number of regular CC and authorizes a further 10,000 regular CC for the platform Treasury. A payment of 5,000 CC debits 15,000 CC. Trial credits and funds already held are excluded. The service commits both movements together and all three statements carry the same reference.

The personal statement includes `transferFee` and `transferMinimum` when sending is enabled. Submit the displayed fee with a new transfer. Reopening the signed `transfer-receipt` for its client reference is read-only. Replaying an accepted payment returns the original receipt, including a zero fee for earlier transfers. Turning off new transfers leaves the statements and receipt lookup available.
