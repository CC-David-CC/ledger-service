"""Registered-account Ledger commands executed by the scoped PostgreSQL service."""

from contextlib import contextmanager
import uuid

import psycopg
from psycopg.types.json import Jsonb

from .ledger import InsufficientCredits, LedgerError, LedgerUnavailable, RetiredAccount


class _BoundLedger:
    def __init__(self, service, origin, thumbprint):
        self.service = service
        with self.connect() as db:
            rows = db.execute(
                "SELECT origin,key_thumbprint,current_database(),inet_server_addr(),inet_server_port() "
                "FROM webos_ledger.bound_authority()"
            ).fetchall()
        if len(rows) != 1 or rows[0][:2] != (origin, thumbprint):
            raise ValueError("Ledger is unavailable or bound to a different issuer")
        self.database = rows[0][2:]

    @contextmanager
    def connect(self):
        try:
            with psycopg.connect(
                service=self.service,
                connect_timeout=4,
                options="-c search_path=pg_catalog -c lock_timeout=4000 -c statement_timeout=15000",
            ) as db:
                yield db
        except psycopg.Error as error:
            if isinstance(error, psycopg.OperationalError) or error.sqlstate in (
                "55P03", "57014", "40P01", "40001",
            ):
                raise LedgerUnavailable(
                    "Ledger is temporarily unavailable. Retry with the same reference."
                ) from None
            raise


class PostgresComputeLedger(_BoundLedger):
    """Trusted paid queue adapter. Each request owns exactly one durable hold."""

    def __init__(self, service, origin, thumbprint):
        super().__init__(service, origin, thumbprint)
        with self.connect() as db:
            scopes = db.execute("""
                SELECT has_function_privilege('webos_ledger.compute_charge(text,uuid,text,bigint,text)','EXECUTE'),
                       has_function_privilege('webos_ledger.account_command(text,uuid,jsonb,boolean)','EXECUTE'),
                       has_table_privilege('webos_ledger.operations','INSERT')
            """).fetchone()
        if scopes != (True, False, False):
            raise ValueError("Configure a scoped compute credit login")

    def statement(self, subject, *, limit=1):
        with self.connect() as db:
            (available,) = db.execute(
                "SELECT webos_ledger.compute_available(%s)", (subject,)
            ).fetchone()
            return {"available": available}

    def _charge(self, action, reference, subject, amount=None, description=None):
        prefix, separator, job = reference.partition(":")
        try:
            job_id = uuid.UUID(job)
        except ValueError:
            raise LedgerError("Invalid compute reference.") from None
        if prefix != "gpu" or not separator or str(job_id) != job or job_id.version != 4:
            raise LedgerError("Invalid compute reference.")
        try:
            with self.connect() as db:
                (result,) = db.execute(
                    "SELECT webos_ledger.compute_charge(%s,%s,%s,%s,%s)",
                    (action, job_id, subject, amount, description),
                ).fetchone()
                return result
        except psycopg.Error as error:
            domain = {"P4801": LedgerError, "P4803": InsufficientCredits, "P4804": RetiredAccount}
            if error.sqlstate in domain:
                raise domain[error.sqlstate](error.diag.message_primary) from None
            raise

    def reserve(self, reference, subject, amount, description):
        return self._charge("reserve", reference, subject, amount, description)

    def settle(self, reference, subject):
        return self._charge("settle", reference, subject)

    def release(self, reference, subject):
        return self._charge("release", reference, subject)


class PostgresLedgerGateway(_BoundLedger):
    account_timing = None

    def __init__(self, service, origin, thumbprint, *, transfers=False, compute_service=None):
        super().__init__(service, origin, thumbprint)
        self.transfers = transfers
        self.ledger = None
        with self.connect() as db:
            self.refills, = db.execute("""
                SELECT coalesce(has_function_privilege(to_regprocedure('webos_ledger.refill_command(text,uuid,jsonb)'), 'EXECUTE'), false)
            """).fetchone()
        if compute_service:
            self.ledger = PostgresComputeLedger(compute_service, origin, thumbprint)
            if self.ledger.database != self.database:
                raise ValueError("Compute and Ledger must use the same database")

    def dispatch(self, principal, request):
        if principal.kind != "registered":
            raise LedgerError("Sign in to use Ledger.")
        try:
            sid = uuid.UUID(principal.sid)
        except (TypeError, ValueError, AttributeError):
            raise LedgerError("Sign in to use Ledger.") from None
        if str(sid) != principal.sid:
            raise LedgerError("Sign in to use Ledger.")
        try:
            with self.connect() as db:
                if request.get("operation") in ("refill", "refill-receipt"):
                    if not self.refills:
                        raise LedgerError("Sponsored refills are unavailable.")
                    value, = db.execute("SELECT webos_ledger.refill_command(%s,%s,%s)",
                                        (principal.sub, sid, Jsonb(request))).fetchone()
                else:
                    value, = db.execute("SELECT webos_ledger.account_command(%s,%s,%s,%s)",
                                        (principal.sub, sid, Jsonb(request), self.transfers)).fetchone()
                if self.refills and request.get("operation") == "statement" and request.get("treasury") is True:
                    value["sponsoredRefills"] = True
                if self.account_timing and request.get("operation") == "statement" and not request.get("treasury", False):
                    value["accountTiming"] = self.account_timing(principal.sub, available=int(value["available"]))
                return value
        except psycopg.Error as error:
            if error.sqlstate in ("P4803", "P4804"):
                kind = InsufficientCredits if error.sqlstate == "P4803" else RetiredAccount
                raise kind(error.diag.message_primary) from None
            if error.sqlstate in ("P4801", "P4802"):
                message = error.diag.message_primary
                if request.get("operation") == "transfer" and error.sqlstate == "P4802":
                    return {"status": "declined", "message": message}
                raise LedgerError(message) from None
            raise
