"""The durable credit ledger. Only trusted server callers can post movements."""

from contextlib import closing, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

SUPPLY = 9_000_000_000_000_000_000
SIGNUP_AMOUNT = 10_000
RENEWAL_PRICE = 200
TRANSFER_FEE = 10_000
TREASURY = "treasury"
SUBJECT = re.compile(r"user:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
REFERENCE = re.compile(r"[A-Za-z0-9:/._-]{1,180}")
OPERATIONS = f"""CREATE TABLE operations (
    seq INTEGER PRIMARY KEY,
    reference TEXT NOT NULL UNIQUE,
    subject TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'grant', 'hold', 'reversal', 'retire', 'transfer')),
    amount INTEGER NOT NULL CHECK (amount BETWEEN 0 AND {SUPPLY}),
    description TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('held', 'posted', 'released')),
    created_at INTEGER NOT NULL,
    finished_at INTEGER,
    related TEXT UNIQUE REFERENCES operations(reference),
    CHECK ((status = 'held' AND finished_at IS NULL)
         OR (status != 'held' AND finished_at IS NOT NULL))
) STRICT"""
OPERATIONS_INDEX = "CREATE INDEX IF NOT EXISTS operations_subject ON operations(subject, seq)"
DESTINATIONS_INDEX = "CREATE INDEX IF NOT EXISTS movement_destination ON movements(destination, operation)"
SPONSORED_REFILLS = """CREATE TABLE IF NOT EXISTS sponsored_refill (
    operation INTEGER PRIMARY KEY REFERENCES operations(seq),
    authorized_by TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (length(trim(purpose)) BETWEEN 1 AND 160)
) STRICT"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS treasury (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    operator TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS wallets (
    id TEXT PRIMARY KEY,
    subject TEXT,
    bucket TEXT NOT NULL CHECK (bucket IN ('treasury', 'trial', 'regular')),
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance BETWEEN 0 AND {SUPPLY}),
    held INTEGER NOT NULL DEFAULT 0 CHECK (held BETWEEN 0 AND balance),
    CHECK ((bucket = 'treasury' AND subject IS NULL AND id = 'treasury')
         OR (bucket IN ('trial', 'regular') AND subject IS NOT NULL
         AND id = bucket || ':' || subject)),
    UNIQUE (subject, bucket)
) STRICT;
CREATE TABLE IF NOT EXISTS retired (
    subject TEXT PRIMARY KEY,
    retired_at INTEGER NOT NULL
) STRICT;
{OPERATIONS.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1)};
{OPERATIONS_INDEX};
CREATE TABLE IF NOT EXISTS movements (
    id INTEGER PRIMARY KEY,
    operation INTEGER NOT NULL REFERENCES operations(seq),
    source TEXT REFERENCES wallets(id),
    destination TEXT NOT NULL REFERENCES wallets(id),
    amount INTEGER NOT NULL CHECK (amount BETWEEN 1 AND {SUPPLY}),
    CHECK (source IS NULL OR source <> destination)
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS one_issuance ON movements((1)) WHERE source IS NULL;
{DESTINATIONS_INDEX};
CREATE TABLE IF NOT EXISTS allocations (
    operation INTEGER NOT NULL REFERENCES operations(seq),
    wallet TEXT NOT NULL REFERENCES wallets(id),
    amount INTEGER NOT NULL CHECK (amount BETWEEN 1 AND {SUPPLY}),
    PRIMARY KEY (operation, wallet)
) STRICT;
{SPONSORED_REFILLS};
"""


class LedgerError(ValueError):
    """A ledger operation could not be applied."""


class LedgerUnavailable(LedgerError):
    """The outcome needs a retry with the original reference."""

class InsufficientCredits(LedgerError):
    """A definite insufficient-balance decision."""

class RetiredAccount(LedgerError):
    """This subject can no longer start a ledger operation."""


def account_subject(value):
    if not isinstance(value, str) or not SUBJECT.fullmatch(value):
        raise LedgerError("A registered account ID is required.")
    return value


def operation_reference(value):
    if not isinstance(value, str) or not REFERENCE.fullmatch(value):
        raise LedgerError("Invalid operation reference.")
    return value


def credit_amount(value):
    if type(value) is not int or not 1 <= value <= SUPPLY:
        raise LedgerError("Use a positive whole-credit amount.")
    return value


def description_text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 160 or not value.isprintable():
        raise LedgerError("Invalid credit statement description.")
    return value


class Ledger:
    def __init__(self, directory, clock=time.time, *, create=False):
        directory = Path(directory).absolute()
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise LedgerError("An owned private ledger directory is required.")
        self.path = directory / "credits.sqlite3"
        self.clock = clock
        if create:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        info = self.path.lstat()
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
        ):
            raise LedgerError("An owned private ledger database is required.")
        if create:
            with self.connection(write=True) as db:
                self._install(db)
        else:
            with self.connection() as db:
                self._verified_issuance(db)

    @staticmethod
    def _install(db):
        for statement in SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)

    def install_transfers(self):
        """Expand the operation kinds without changing historical references or movements."""
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=8)) as db:
            # SQLite requires foreign keys to be disabled before rebuilding a referenced table.
            db.execute("PRAGMA foreign_keys=OFF")
            with db:
                db.execute("BEGIN IMMEDIATE")
                schema, = db.execute("SELECT sql FROM sqlite_schema WHERE name='operations'").fetchone()
                schema = schema.replace('CREATE TABLE "operations"', 'CREATE TABLE operations', 1)
                if schema != OPERATIONS:
                    if schema != OPERATIONS.replace(", 'transfer'", "", 1):
                        raise LedgerError("Unknown ledger operation schema.")
                    db.execute(OPERATIONS.replace('CREATE TABLE operations', 'CREATE TABLE operations_new', 1))
                    db.execute("INSERT INTO operations_new SELECT * FROM operations")
                    db.execute("DROP TABLE operations")
                    db.execute("ALTER TABLE operations_new RENAME TO operations")
                    if db.execute("PRAGMA foreign_key_check").fetchone():
                        raise LedgerError("Ledger references did not survive migration.")
                db.execute(OPERATIONS_INDEX)
                db.execute(DESTINATIONS_INDEX)

    def _verified_issuance(self, db):
        issue = self._find(db, "treasury:issuance")
        if issue is None or issue["amount"] != SUPPLY:
            raise LedgerError("The Treasury must have the configured initial supply.")
        return issue

    @contextmanager
    def connection(self, *, write=False):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=8)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def initialize(self, operator):
        """Assign the verified operator and issue the fixed supply exactly once."""
        operator = account_subject(operator)
        with self.connection(write=True) as db:
            row = db.execute("SELECT operator FROM treasury WHERE singleton=1").fetchone()
            if row:
                if row["operator"] != operator:
                    raise LedgerError("The Treasury already has an operator.")
                return self._result(self._verified_issuance(db))
            db.execute("INSERT INTO treasury VALUES (1, ?)", (operator,))
            db.execute("INSERT INTO wallets(id, bucket) VALUES (?, 'treasury')", (TREASURY,))
            op = self._create(db, "treasury:issuance", None, "issue", SUPPLY, "Treasury issuance")
            self._move(db, op["seq"], None, TREASURY, SUPPLY)
            return self._result(op)

    def is_operator(self, subject):
        subject = account_subject(subject)
        with self.connection() as db:
            return self._operator(db, subject)

    @staticmethod
    def _operator(db, subject):
        return db.execute("SELECT 1 FROM treasury WHERE operator=?", (subject,)).fetchone() is not None

    @staticmethod
    def _find(db, ref):
        return db.execute("SELECT * FROM operations WHERE reference=?", (ref,)).fetchone()

    @staticmethod
    def _existing(row, subject, kind, amount, description):
        if tuple(row[k] for k in ("subject", "kind", "amount", "description")) != (subject, kind, amount, description):
            raise LedgerError("This operation reference already describes different work.")
        return Ledger._result(row)

    def _create(self, db, ref, subject, kind, amount, description, *, status="posted", related=None):
        now = int(self.clock())
        db.execute(
            """INSERT INTO operations(reference,subject,kind,amount,description,status,created_at,finished_at,related)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (ref, subject, kind, amount, description, status, now, None if status == "held" else now, related),
        )
        return self._find(db, ref)

    @staticmethod
    def _result(row):
        return {
            "reference": row["reference"], "kind": row["kind"], "amount": str(row["amount"]),
            "description": row["description"], "status": row["status"], "createdAt": row["created_at"],
            "finishedAt": row["finished_at"], "related": row["related"],
        }

    @staticmethod
    def _wallet(db, subject, bucket):
        key = bucket + ":" + subject
        db.execute("INSERT OR IGNORE INTO wallets(id,subject,bucket) VALUES (?,?,?)", (key, subject, bucket))
        return key

    @staticmethod
    def _require_active(db, subject):
        if db.execute("SELECT 1 FROM retired WHERE subject=?", (subject,)).fetchone():
            raise RetiredAccount("This credit account has been retired.")

    @staticmethod
    def _move(db, op, source, destination, amount):
        if source is not None:
            taken = db.execute(
                "UPDATE wallets SET balance=balance-? WHERE id=? AND balance-held>=?",
                (amount, source, amount),
            )
            if taken.rowcount != 1:
                raise InsufficientCredits("Insufficient available credits.")
        if db.execute("UPDATE wallets SET balance=balance+? WHERE id=?", (amount, destination)).rowcount != 1:
            raise LedgerError("The destination credit account is missing.")
        db.execute(
            "INSERT INTO movements(operation,source,destination,amount) VALUES (?,?,?,?)",
            (op, source, destination, amount),
        )

    def signup(self, subject):
        subject = account_subject(subject)
        return self._grant("signup:" + subject, subject, SIGNUP_AMOUNT, "Signup grant", "trial")

    def grant(self, actor, reference, subject, amount):
        actor = account_subject(actor)
        reference = "grant:" + operation_reference(reference)
        return self._grant(reference, subject, amount, "Treasury grant", "regular", actor=actor)

    def refill(self, actor, reference, subject, amount, purpose, *, recipient_active=True):
        if not isinstance(purpose, str) or not purpose or purpose != purpose.strip():
            raise LedgerError("Enter a refill purpose of up to 160 characters.")
        return self._grant("refill:" + operation_reference(reference), subject, amount, "Sponsored refill",
                           "trial", actor=account_subject(actor), purpose=description_text(purpose),
                           recipient_active=recipient_active)

    @staticmethod
    def _refill_receipt(db, row):
        detail = db.execute("SELECT authorized_by,purpose FROM sponsored_refill WHERE operation=?", (row["seq"],)).fetchone()
        if detail is None:
            raise LedgerUnavailable("The refill receipt could not be reconciled.")
        return {**Ledger._result(row), "authorizedBy": detail["authorized_by"], "purpose": detail["purpose"],
                "source": TREASURY, "beneficiary": row["subject"], "bucket": "trial"}

    def refill_receipt(self, actor, reference):
        ref = "refill:" + operation_reference(reference)
        with self.connection() as db:
            if not self._operator(db, account_subject(actor)):
                raise LedgerError("Treasury permission is required.")
            row = self._find(db, ref)
            return self._refill_receipt(db, row) if row else {"status": "unposted"}

    def _grant(self, ref, subject, amount, description, bucket, *, actor=None, purpose=None, recipient_active=True):
        subject = account_subject(subject)
        amount = credit_amount(amount)
        with self.connection(write=True) as db:
            if actor is not None and not self._operator(db, actor):
                raise LedgerError("Treasury permission is required.")
            if row := self._find(db, ref):
                receipt = self._existing(row, subject, "grant", amount, description)
                if purpose is not None:
                    receipt = self._refill_receipt(db, row)
                    if (receipt["authorizedBy"], receipt["purpose"]) != (actor, purpose):
                        raise LedgerError("This refill reference already describes different work.")
                return receipt
            if not recipient_active:
                raise LedgerError("That credit account is unavailable.")
            self._require_active(db, subject)
            destination = self._wallet(db, subject, bucket)
            op = self._create(db, ref, subject, "grant", amount, description)
            self._move(db, op["seq"], TREASURY, destination, amount)
            if purpose is not None:
                # Earlier SQLite stores gain this relation at their first refill.
                db.execute(SPONSORED_REFILLS)
                db.execute("INSERT INTO sponsored_refill VALUES (?,?,?)", (op["seq"], actor, purpose))
                return self._refill_receipt(db, op)
            return self._result(op)

    @staticmethod
    def _transfer_reference(sender, reference):
        return "transfer:" + sha256((sender + ":" + operation_reference(reference)).encode()).hexdigest()

    def _transfer_receipt(self, db, row):
        recipient, fee = db.execute(
            """SELECT max(CASE WHEN w.bucket='regular' THEN w.subject END),
                      sum(CASE WHEN w.bucket='treasury' THEN m.amount ELSE 0 END)
               FROM movements m JOIN wallets w ON w.id=m.destination WHERE m.operation=?""",
            (row["seq"],),
        ).fetchone()
        return {**self._result(row), "sender": row["subject"], "recipient": recipient,
                "fee": str(fee), "totalDebit": str(row["amount"] + fee)}

    def transfer_receipt(self, sender, reference):
        ref = self._transfer_reference(account_subject(sender), reference)
        with self.connection() as db:
            row = self._find(db, ref)
            return self._transfer_receipt(db, row) if row else {"status": "unposted"}

    def transfer(self, sender, reference, recipient, amount, *, accepted_fee=None, recipient_active=True):
        sender, recipient = account_subject(sender), account_subject(recipient)
        amount = credit_amount(amount)
        if sender == recipient:
            raise LedgerError("Choose a different account.")
        ref = self._transfer_reference(sender, reference)
        description = "Account transfer"
        destination = "regular:" + recipient
        with self.connection(write=True) as db:
            if row := self._find(db, ref):
                self._existing(row, sender, "transfer", amount, description)
                result = self._transfer_receipt(db, row)
                if result["recipient"] != recipient:
                    raise LedgerError("This transfer reference already has a different recipient.")
                return result
            if accepted_fee != TRANSFER_FEE:
                raise LedgerError("Review and confirm the current transfer fee.")
            if not recipient_active:
                raise LedgerError("That credit account is unavailable.")
            self._require_active(db, sender)
            self._require_active(db, recipient)
            self._wallet(db, recipient, "regular")
            op = self._create(db, ref, sender, "transfer", amount, description)
            try:
                self._move(db, op["seq"], "regular:" + sender, destination, amount)
                self._move(db, op["seq"], "regular:" + sender, TREASURY, TRANSFER_FEE)
            except InsufficientCredits:
                raise InsufficientCredits("Insufficient transferable credits.") from None
            return self._transfer_receipt(db, op)

    def reserve(self, reference, subject, amount, description):
        ref = operation_reference(reference)
        subject = account_subject(subject)
        amount = credit_amount(amount)
        description = description_text(description)
        with self.connection(write=True) as db:
            return self._reserve(db, ref, subject, amount, description)

    def _reserve(self, db, ref, subject, amount, description):
        if row := self._find(db, ref):
            return self._existing(row, subject, "hold", amount, description)
        self._require_active(db, subject)
        wallets = db.execute(
            """SELECT id, balance-held AS available FROM wallets
               WHERE subject=? AND balance>held ORDER BY CASE bucket WHEN 'trial' THEN 0 ELSE 1 END""",
            (subject,),
        ).fetchall()
        if sum(row["available"] for row in wallets) < amount:
            raise InsufficientCredits("Insufficient available credits.")
        op = self._create(db, ref, subject, "hold", amount, description, status="held")
        remaining = amount
        for wallet in wallets:
            allocated = min(remaining, wallet["available"])
            db.execute("UPDATE wallets SET held=held+? WHERE id=?", (allocated, wallet["id"]))
            db.execute("INSERT INTO allocations VALUES (?,?,?)", (op["seq"], wallet["id"], allocated))
            remaining -= allocated
            if remaining == 0:
                break
        return self._result(op)

    def settle(self, reference, subject):
        with self.connection(write=True) as db:
            return self._finish(db, operation_reference(reference), account_subject(subject), "posted")

    def release(self, reference, subject):
        with self.connection(write=True) as db:
            return self._finish(db, operation_reference(reference), account_subject(subject), "released")

    def _finish(self, db, ref, subject, status):
        row = self._find(db, ref)
        if not row or row["kind"] != "hold" or row["subject"] != subject:
            raise LedgerError("Credit hold unavailable.")
        if row["status"] == status:
            return self._result(row)
        if row["status"] != "held":
            raise LedgerError("This credit hold is already closed.")
        for allocation in db.execute("SELECT wallet,amount FROM allocations WHERE operation=?", (row["seq"],)):
            wallet, amount = allocation
            db.execute("UPDATE wallets SET held=held-? WHERE id=?", (amount, wallet))
            if status == "posted":
                self._move(db, row["seq"], wallet, TREASURY, amount)
        db.execute("UPDATE operations SET status=?,finished_at=? WHERE seq=?", (status, int(self.clock()), row["seq"]))
        return self._result(self._find(db, ref))

    def renew(self, subject, due):
        subject = account_subject(subject)
        ref = self._renewal_reference(subject, due)
        with self.connection(write=True) as db:
            self._reserve(db, ref, subject, RENEWAL_PRICE, "Four-hour renewal")
            return self._finish(db, ref, subject, "posted")

    @staticmethod
    def _renewal_reference(subject, due):
        if type(due) is not int or not 0 < due <= 253402300799:
            raise LedgerError("Invalid account renewal time.")
        return f"renewal:{subject}:{due}"

    def renew_or_retire(self, subject, due):
        """Make a scheduled renewal and the fallback retirement decision mutually exclusive."""
        subject = account_subject(subject)
        ref = self._renewal_reference(subject, due)
        with self.connection(write=True) as db:
            if row := self._find(db, ref):
                return self._result(row)
            if row := self._find(db, "retire:" + subject):
                return self._result(row)
            try:
                self._reserve(db, ref, subject, RENEWAL_PRICE, "Four-hour renewal")
            except InsufficientCredits:
                return self._retire(db, subject)
            return self._finish(db, ref, subject, "posted")

    def reverse(self, actor, reference):
        actor = account_subject(actor)
        original = operation_reference(reference)
        ref = "reversal:" + original
        with self.connection(write=True) as db:
            if not self._operator(db, actor):
                raise LedgerError("Treasury permission is required.")
            if row := self._find(db, ref):
                return self._result(row)
            charge = self._find(db, original)
            if not charge or (charge["kind"], charge["status"]) != ("hold", "posted"):
                raise LedgerError("Settled charge unavailable.")
            self._require_active(db, charge["subject"])
            op = self._create(
                db, ref, charge["subject"], "reversal", charge["amount"], "Charge reversal", related=original
            )
            for allocation in db.execute("SELECT wallet,amount FROM allocations WHERE operation=?", (charge["seq"],)):
                self._move(db, op["seq"], TREASURY, allocation["wallet"], allocation["amount"])
            return self._result(op)

    @staticmethod
    def _balances(db, subject):
        rows = db.execute("SELECT bucket,balance,held FROM wallets WHERE subject IS ?", (subject,)).fetchall()
        settled = sum(row["balance"] for row in rows)
        held = sum(row["held"] for row in rows)
        trial = next((row["balance"] for row in rows if row["bucket"] == "trial"), 0)
        transferable = next((row["balance"] - row["held"] for row in rows if row["bucket"] == "regular"), 0)
        return {"available": str(settled - held), "balance": str(settled), "held": str(held), "trial": str(trial),
                "transferable": str(transferable)}

    def retire(self, subject):
        subject = account_subject(subject)
        with self.connection(write=True) as db:
            return self._retire(db, subject)

    def _retire(self, db, subject):
        ref = "retire:" + subject
        if row := self._find(db, ref):
            return self._result(row)
        balances = self._balances(db, subject)
        if balances["held"] != "0":
            raise LedgerError("A credit hold is still awaiting resolution.")
        trial = int(balances["trial"])
        db.execute("INSERT INTO retired VALUES (?,?)", (subject, int(self.clock())))
        op = self._create(db, ref, subject, "retire", trial, "Unused trial credits returned")
        if trial:
            self._move(db, op["seq"], "trial:" + subject, TREASURY, trial)
        return self._result(op)

    def statement(self, actor, *, treasury=False, before=None, limit=50):
        actor = account_subject(actor)
        if type(treasury) is not bool or type(limit) is not int or not 1 <= limit <= 200:
            raise LedgerError("Invalid statement page.")
        if before is not None and (type(before) is not int or not 1 <= before < 2**53):
            raise LedgerError("Invalid statement position.")
        with self.connection() as db:
            operator = self._operator(db, actor)
            if treasury and not operator:
                raise LedgerError("Treasury permission is required.")
            subject = None if treasury else actor
            if treasury:
                visibility = "EXISTS (SELECT 1 FROM movements WHERE operation=o.seq AND (source='treasury' OR destination='treasury'))"
                delta = """coalesce((SELECT sum(CASE WHEN destination='treasury' THEN amount ELSE -amount END)
                                      FROM movements WHERE operation=o.seq AND (source='treasury' OR destination='treasury')),0)"""
            else:
                visibility = """o.seq IN (SELECT seq FROM operations WHERE subject=:actor UNION ALL
                                SELECT m.operation FROM movements m JOIN operations t ON t.seq=m.operation
                                WHERE m.destination=:wallet AND t.kind='transfer')"""
                delta = """CASE o.kind WHEN 'grant' THEN o.amount WHEN 'reversal' THEN o.amount
                           WHEN 'retire' THEN -o.amount WHEN 'transfer' THEN
                             CASE WHEN o.subject=:actor THEN -o.amount ELSE o.amount END WHEN 'hold' THEN
                             CASE WHEN o.status='posted' THEN -o.amount ELSE 0 END ELSE 0 END"""
            if before is not None:
                visibility += " AND o.seq<:before"
            rows = db.execute(
                f"SELECT o.*, {delta} AS delta FROM operations o WHERE {visibility} ORDER BY seq DESC LIMIT :limit",
                {"actor": actor, "wallet": "regular:" + actor, "before": before, "limit": limit + 1},
            ).fetchall()
            entries = []
            for row in rows[:limit]:
                entry = {**self._result(row), "delta": str(row["delta"])}
                if row["kind"] == "transfer":
                    entry.update(self._transfer_receipt(db, row))
                    if treasury:
                        entry["description"] = "Transfer fee received"
                    elif row["subject"] == actor:
                        entry.update(description="Transfer sent", delta="-" + entry["totalDebit"])
                    else:
                        entry["description"] = "Transfer received"
                elif row["kind"] == "grant" and row["reference"].startswith("refill:"):
                    entry.update(self._refill_receipt(db, row))
                entries.append(entry)
            return {
                **self._balances(db, subject),
                "treasuryAllowed": operator,
                "entries": entries,
                "nextBefore": rows[limit - 1]["seq"] if len(rows) > limit else None,
            }
