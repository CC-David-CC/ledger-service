"""Registered-account Ledger commands executed by the scoped PostgreSQL service."""

import uuid

import psycopg
from psycopg.types.json import Jsonb

from .ledger import LedgerError, LedgerUnavailable


class PostgresLedgerGateway:
    def __init__(self, service, origin, thumbprint, *, transfers=False):
        self.service = service
        self.transfers = transfers
        with self.connect() as db:
            binding = db.execute("SELECT * FROM webos_ledger.bound_authority()").fetchall()
            if binding != [(origin, thumbprint)]:
                raise ValueError("Ledger is unavailable or bound to a different issuer")

    def connect(self):
        return psycopg.connect(
            service=self.service,
            connect_timeout=4,
            options="-c search_path=pg_catalog -c lock_timeout=4000 -c statement_timeout=15000",
        )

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
                (value,) = db.execute(
                    "SELECT webos_ledger.account_command(%s,%s,%s,%s)",
                    (principal.sub, sid, Jsonb(request), self.transfers),
                ).fetchone()
                return value
        except psycopg.Error as error:
            if error.sqlstate in ("P4801", "P4802"):
                message = error.diag.message_primary
                if request.get("operation") == "transfer" and error.sqlstate == "P4802":
                    return {"status": "declined", "message": message}
                raise LedgerError(message) from None
            if isinstance(error, psycopg.OperationalError) or error.sqlstate in (
                "55P03",
                "57014",
                "40P01",
                "40001",
            ):
                raise LedgerUnavailable(
                    "Ledger is temporarily unavailable. Retry with the same reference."
                ) from None
            raise
