"""Import a private stopped ledger and reconcile its six original relations before commit."""

import hashlib
import json
import re

COLUMNS = {
    "treasury": ("singleton", "operator"),
    "wallets": ("id", "subject", "bucket", "balance", "held"),
    "retired": ("subject", "retired_at"),
    "operations": (
        "seq",
        "reference",
        "subject",
        "kind",
        "amount",
        "description",
        "status",
        "created_at",
        "finished_at",
        "related",
    ),
    "movements": ("id", "operation", "source", "destination", "amount"),
    "allocations": ("operation", "wallet", "amount"),
}
SUPPLY = 9_000_000_000_000_000_000
REFILLS = {"sponsored_refill": ("operation", "authorized_by", "purpose")}


def ordered(rows):
    return sorted(map(list, rows), key=lambda row: json.dumps(row, ensure_ascii=True, separators=(",", ":")))


def capture_sqlite(db):
    if (
        db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchall()
    ):
        raise ValueError("Source ledger failed integrity checks")
    names = {
        name
        for (name,) in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )
    }
    if names not in (set(COLUMNS), set(COLUMNS) | set(REFILLS)):
        raise ValueError("Unexpected ledger tables")
    result = {}
    for name, columns in (COLUMNS | REFILLS).items():
        if name not in names:
            continue
        if {row[1] for row in db.execute("PRAGMA table_info(" + name + ")")} != set(columns):
            raise ValueError("Unexpected source columns in " + name)
        rows = ordered(db.execute("SELECT " + ",".join(columns) + " FROM " + name))
        if name not in REFILLS or rows:
            result[name] = rows
    return result


def capture_postgres(db, relations=None):
    return {
        name: ordered(db.execute("SELECT " + ",".join(columns) + " FROM webos_ledger." + name))
        for name, columns in (COLUMNS if relations is None else relations).items()
    }


def snapshot_digest(source):
    return hashlib.sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).digest()


def apply(db, source, *, origin, thumbprint):
    from psycopg import sql

    db.execute("SELECT pg_advisory_xact_lock(4833,1)")
    if db.execute("SELECT origin,key_thumbprint FROM webos_identity.authority").fetchall() != [
        (origin, thumbprint)
    ]:
        raise ValueError("Issuer binding differs")
    relations = COLUMNS | REFILLS if "sponsored_refill" in source else COLUMNS
    if set(source) != set(relations):
        raise ValueError("Incomplete ledger snapshot")
    digest = snapshot_digest(source)
    accepted = db.execute("SELECT source_digest FROM webos_ledger.legacy_import").fetchone()
    if accepted:
        if accepted[0] != digest:
            raise ValueError("This ledger already accepted a different source")
        return {"status": "already-imported"}
    db.execute(
        "LOCK TABLE webos_ledger.treasury,webos_ledger.wallet,webos_ledger.operations,webos_ledger.retired,"
        "webos_ledger.movements,webos_ledger.allocations IN ACCESS EXCLUSIVE MODE"
    )
    if "sponsored_refill" in source:
        if not db.execute("SELECT to_regclass('webos_ledger.sponsored_refill') IS NOT NULL").fetchone()[0]:
            raise ValueError("Apply the sponsored refill migration before importing refill receipts")
        db.execute("LOCK TABLE webos_ledger.sponsored_refill IN ACCESS EXCLUSIVE MODE")
    if any(capture_postgres(db, relations).values()):
        raise ValueError("Expected a virgin ledger")
    if len(source["treasury"]) != 1:
        raise ValueError("One initialized treasury is required")
    # A deleted account may still appear in the original book. Reserve its subject
    # for history without creating a login, session, wallet grant or membership.
    subjects = {
        row[COLUMNS[name].index(column)]
        for name, column in (
            ("treasury", "operator"),
            ("wallets", "subject"),
            ("retired", "subject"),
            ("operations", "subject"),
        )
        for row in source[name]
    } - {None}
    subjects.update(row[1] for row in source.get("sponsored_refill", ()))
    if not all(
        re.fullmatch(r"user:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", subject) for subject in subjects
    ):
        raise ValueError("Invalid historical ledger subject")
    added = db.execute(
        "INSERT INTO webos_identity.subject SELECT subject FROM unnest(%s::text[]) s(subject) "
        "ON CONFLICT DO NOTHING RETURNING subject",
        (sorted(subjects),),
    ).fetchall()
    # The account importer may have flushed all deferred constraints in this
    # transaction. A ledger receipt precedes its movement and allocation rows.
    db.execute("SET CONSTRAINTS ALL DEFERRED")
    with db.cursor() as cur:
        for name, columns in relations.items():
            values = source[name]
            table = name
            identity = name in ("operations", "movements")
            if name == "wallets":
                table, columns = "wallet", columns[:3]
                values = [row[:3] for row in values]
            stmt = sql.SQL("INSERT INTO {} ({}) {} VALUES ({})").format(
                sql.Identifier("webos_ledger", table),
                sql.SQL(",").join(map(sql.Identifier, columns)),
                sql.SQL("OVERRIDING SYSTEM VALUE" if identity else ""),
                sql.SQL(",").join(sql.Placeholder() for _ in columns),
            )
            cur.executemany(stmt, values)
    transfer_ids = {op[0] for op in source["operations"] if op[3] == "transfer"}
    if any(op in transfer_ids and destination == "treasury"
           for _, op, _, destination, _ in source["movements"]):
        if not db.execute("""
                SELECT 1 FROM information_schema.columns WHERE table_schema='webos_ledger'
                AND table_name='operations' AND column_name='transfer_fee'""").fetchone():
            raise ValueError("Apply the transfer fee migration before importing fee-bearing payments")
        db.execute("""
            UPDATE webos_ledger.operations o SET transfer_fee=m.amount FROM webos_ledger.movements m
            WHERE o.kind='transfer' AND m.operation=o.seq AND m.destination='treasury'
        """)
    db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    if "sponsored_refill" in source and db.execute("""
        SELECT EXISTS(SELECT FROM webos_ledger.sponsored_refill r JOIN webos_ledger.operations o ON o.seq=r.operation
           WHERE o.kind<>'grant' OR NOT starts_with(o.reference,'refill:') OR NOT EXISTS(
             SELECT FROM webos_ledger.movements m WHERE m.operation=o.seq AND m.source='treasury'
                AND m.destination='trial:'||o.subject AND m.amount=o.amount))
    """).fetchone()[0]:
        raise ValueError("A refill did not reconcile to its beneficiary's trial wallet")
    for table in ("operations", "movements"):
        next_id = max((row[0] for row in source[table]), default=0) + 1
        db.execute(
            sql.SQL("ALTER TABLE {} ALTER COLUMN {} RESTART WITH {}").format(
                sql.Identifier("webos_ledger", table), sql.Identifier(COLUMNS[table][0]), sql.Literal(next_id)
            )
        )
    reconstructed = capture_postgres(db, relations)
    for name in relations:
        if reconstructed[name] != source[name]:
            raise ValueError("Reconstruction differs in " + name)
    total, valid = db.execute(
        "SELECT sum(balance),bool_and(held BETWEEN 0 AND balance) FROM webos_ledger.wallets"
    ).fetchone()
    (issuance,) = db.execute(
        "SELECT count(*) FROM webos_ledger.movements m JOIN webos_ledger.operations o "
        "ON o.seq=m.operation WHERE m.source IS NULL AND o.kind='issue' AND m.amount=o.amount"
    ).fetchone()
    if total != SUPPLY or not valid or issuance != 1:
        raise ValueError("Treasury issuance, held funds or conserved supply differs")
    db.execute("INSERT INTO webos_ledger.legacy_import(singleton,source_digest) VALUES(true,%s)", (digest,))
    return {
        "status": "verified",
        "rows": {k: len(v) for k, v in source.items()},
        "archivedSubjects": len(added),
        "allSixRelationsReconstructed": True,
        "fixedSupplyReconciled": True,
        "heldAmountsReconciled": True,
    }
