"""Activate the accepted PostgreSQL credit book on a stopped, paired gateway volume."""

import argparse
import fcntl
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

import psycopg
from cryptography.hazmat.primitives import serialization
from webos_accounts import jose

from import_credits import capture_sqlite, snapshot_digest


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def activate(root, issuer, service):
    marker = root / "development.json"
    metadata = json.loads(marker.read_text())
    if (metadata.get("schema"), metadata.get("status"), metadata.get("accountRegistry")) != (
        "webos-development-state/2",
        "ready",
        "postgresql",
    ):
        raise ValueError("Expected a ready PostgreSQL account gateway")
    key = serialization.load_pem_private_key((issuer / "issuer.pem").read_bytes(), password=None)
    fingerprint = jose.thumbprint(jose.public_jwk(key))
    if metadata.get("issuerThumbprint") != fingerprint:
        raise ValueError("Issuer key differs from the gateway")
    old, archive = root / "ledger", root / "ledger-before-postgres"
    if old.is_symlink() or archive.is_symlink() or old.is_dir() == archive.is_dir():
        raise ValueError("Expected exactly one private source ledger directory")
    if metadata.get("creditLedger", "sqlite") not in ("sqlite", "postgresql"):
        raise ValueError("Unexpected gateway ledger backend")
    source = (old if old.is_dir() else archive) / "credits.sqlite3"
    if source.is_symlink():
        raise ValueError("Expected a direct source ledger file")
    with closing(
        sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=rw", uri=True, timeout=5)
    ) as book:
        book.execute("BEGIN IMMEDIATE")
        digest = snapshot_digest(capture_sqlite(book))
        with psycopg.connect(service=service, connect_timeout=5) as db:
            if db.execute("SELECT * FROM webos_ledger.bound_authority()").fetchall() != [
                (metadata["origin"], fingerprint)
            ]:
                raise ValueError("Credit database belongs to a different issuer")
            if db.execute("SELECT webos_ledger.accepts_import(%s)", (digest,)).fetchone() != (True,):
                raise ValueError("Credit database has not accepted these source facts")
        if old.is_dir():
            old.rename(archive)
            sync_directory(root)
        if metadata.get("creditLedger") != "postgresql":
            metadata["creditLedger"] = "postgresql"
            with NamedTemporaryFile(mode="w", dir=root, delete=False) as staged:
                json.dump(metadata, staged)
                staged.write("\n")
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(staged.name, marker)
            sync_directory(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--issuer-dir", type=Path, required=True)
    parser.add_argument("--ledger-service", required=True)
    args = parser.parse_args()
    with os.fdopen(os.open(args.state_root / ".development.lock", os.O_RDWR | os.O_NOFOLLOW), "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        activate(args.state_root, args.issuer_dir, args.ledger_service)
    print("Paired gateway volume verified and activated.")


if __name__ == "__main__":
    main()
