"""Rehearse or commit a stopped gateway's credit ledger on its own server."""

import argparse
import fcntl
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import psycopg
from cryptography.hazmat.primitives import serialization
from webos_accounts import jose

from import_credits import apply, capture_sqlite


def migrate(root, issuer_dir, service, action):
    marker = json.loads((root / "development.json").read_text())
    if (marker.get("schema"), marker.get("status")) != ("webos-development-state/2", "ready"):
        raise ValueError("Expected an initialized gateway")
    key = serialization.load_pem_private_key((issuer_dir / "issuer.pem").read_bytes(), password=None)
    if key.curve.name != "secp256r1":
        raise ValueError("Expected the WebOS P-256 signing key")
    thumbprint = jose.thumbprint(jose.public_jwk(key))
    if marker.get("accountRegistry") == "postgresql" and marker.get("issuerThumbprint") != thumbprint:
        raise ValueError("Gateway issuer thumbprint differs")
    path = (root / "ledger" / "credits.sqlite3").resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as book:
        book.execute("BEGIN IMMEDIATE")
        contents = capture_sqlite(book)
        with psycopg.connect(service=service, connect_timeout=5) as db:
            db.execute("SET LOCAL lock_timeout='5s'")
            result = apply(db, contents, origin=marker["origin"], thumbprint=thumbprint)
            if action == "rehearse":
                db.rollback()
            else:
                db.commit()
    return {**result, "action": action}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("rehearse", "commit"))
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument(
        "--issuer-dir", type=Path, help="separately provisioned gateway signing key directory"
    )
    parser.add_argument("--migration-service", required=True)
    args = parser.parse_args()
    with os.fdopen(os.open(args.state_root / ".development.lock", os.O_RDWR | os.O_NOFOLLOW), "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = migrate(
            args.state_root,
            args.issuer_dir or args.state_root / "identity",
            args.migration_service,
            args.action,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        raise SystemExit("The gateway still owns this state root") from None
    except psycopg.Error as error:
        raise SystemExit("Ledger migration failed with SQLSTATE " + str(error.sqlstate)) from None
