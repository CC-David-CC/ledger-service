# WebOS Ledger service

Ledger stores fixed-supply whole-credit movements and compute reservations. The Treasury has its own system wallet with a one-time issuance of 9,000,000,000,000,000,000 credits. Its operator is the immutable verified account subject. SQLite stores the balances as signed 64-bit integers. The API returns them to the browser as strings of digits.

Run the service tests with `PYTHONPATH=src python3 -B -m unittest discover -s tests`. For a new isolated installation, initialize the Treasury explicitly with `python3 -m webos_ledger DIRECTORY initialize --accounts-db ISSUER_DB --owner-subject OWNER_ID`. Initialize the owner in the same issuer first. The initializer verifies the enabled dflanag3 account. Repeating the command with the same subject returns the original issuance. The runtime opens only an initialized private database.
