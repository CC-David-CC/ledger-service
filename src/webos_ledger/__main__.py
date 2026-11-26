"""Explicit operator initialization for a private WebOS ledger."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from .ledger import Ledger, LedgerError, account_subject


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    sub = parser.add_subparsers(dest="operation", required=True)
    init = sub.add_parser("initialize")
    init.add_argument("--accounts-db", type=Path, required=True)
    init.add_argument("--owner-subject", required=True)
    args = parser.parse_args()
    subject = account_subject(args.owner_subject)
    issuer = args.accounts_db.absolute()
    with closing(sqlite3.connect(issuer.as_uri() + "?mode=ro", uri=True)) as db:
        owner = db.execute(
            """SELECT 1 FROM accounts JOIN account_policy USING(subject)
               WHERE subject=? AND username='dflanag3' AND disabled=0""", (subject,),
        ).fetchone()
    if owner is None:
        raise LedgerError("The supplied account ID is not the enabled dflanag3 account in this issuer.")
    op = Ledger(args.directory, create=True).initialize(subject)
    print(f"Treasury issuance {op['amount']} verified under {op['reference']}.")


if __name__ == "__main__":
    main()
