"""Registered-account Ledger commands executed by the scoped PostgreSQL service."""

from contextlib import contextmanager
import uuid

import psycopg
from psycopg.types.json import Jsonb

from .ledger import InsufficientCredits, LedgerError, LedgerUnavailable, RetiredAccount
from . import party_wallets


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
            self.refills, self.intro_offers, self.party_wallets, self.period_statements = db.execute("""
                SELECT coalesce(has_function_privilege(to_regprocedure('webos_ledger.refill_command(text,uuid,jsonb)'), 'EXECUTE'), false),
                    EXISTS(SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                      WHERE n.nspname='webos_credit' AND p.proname='publish_offer' AND p.pronargs=6
                      AND has_schema_privilege(n.oid,'USAGE') AND has_function_privilege(p.oid,'EXECUTE')),
                    EXISTS(SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                      WHERE n.nspname='webos_business' AND p.proname='wallet_command' AND p.pronargs=4
                      AND has_schema_privilege(n.oid,'USAGE') AND has_function_privilege(p.oid,'EXECUTE')),
                    coalesce(has_function_privilege(to_regprocedure(
                      'webos_ledger.period_statement(text,uuid,uuid,boolean,bigint,bigint,bigint,bigint,text)'), 'EXECUTE'), false)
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
                op = request.get("operation")
                if isinstance(op, str) and op in party_wallets.REQUIRED:
                    if not self.party_wallets:
                        raise LedgerError("Organization wallets are unavailable.")
                    party_wallets.validate(request)
                    value, = db.execute("SELECT webos_business.wallet_command(%s,%s,%s,%s)",
                                        (principal.sub, sid, Jsonb(request), self.transfers)).fetchone()
                elif op == "period-statement":
                    if not self.period_statements:
                        raise LedgerError("Dated statements are unavailable.")
                    values = self.period_parameters(request)
                    value, = db.execute("SELECT webos_ledger.period_statement(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                        (principal.sub, sid, *values)).fetchone()
                elif op == "resume-account":
                    if (not self.intro_offers or request.get("resource") != "ledger" or request.get("price") != "200"
                            or set(request) - {"sponsorship"} != {"resource", "operation", "due", "price"}
                            or type(request["due"]) is not int or not 0 < request["due"] < 2**53):
                        raise LedgerError("Review the 200 CC renewal for this period.")
                    if "sponsorship" in request:
                        try:
                            sponsorship = uuid.UUID(request["sponsorship"])
                        except (AttributeError, TypeError, ValueError):
                            raise LedgerError("Review the current renewal payer before confirming.") from None
                        supported, = db.execute("""
                            SELECT coalesce(has_function_privilege(
                                to_regprocedure('webos_credit.resume_account(text,uuid,bigint,integer,uuid)'), 'EXECUTE'), false)
                        """).fetchone()
                        if not supported:
                            raise LedgerError("Sponsored renewals are unavailable.")
                        value, = db.execute("SELECT webos_credit.resume_account(%s,%s,%s,%s,%s)",
                                            (principal.sub, sid, request["due"], 200, sponsorship)).fetchone()
                    else:
                        value, = db.execute("SELECT webos_credit.resume_account(%s,%s,%s,%s)",
                                            (principal.sub, sid, request["due"], 200)).fetchone()
                elif request.get("operation") == "publish-intro-offer":
                    if (not self.intro_offers or request.get("resource") != "ledger"
                            or set(request) - {"expectedWelcome"} != {"resource", "operation", "reference", "previous", "periods", "recoveryDays"}
                            or request.get("expectedWelcome", "10000") not in ("10000", "100000", "10000000")
                            or type(request["periods"]) is not int or not 1 <= request["periods"] <= 51
                            or type(request["recoveryDays"]) is not int or not 1 <= request["recoveryDays"] <= 2147483647):
                        raise LedgerError("Invalid introductory terms.")
                    try:
                        reference = uuid.UUID(request["reference"])
                        previous = None if request["previous"] is None else uuid.UUID(request["previous"])
                    except (AttributeError, TypeError, ValueError):
                        raise LedgerError("Invalid offer reference.") from None
                    expected = request.get("expectedWelcome", "10000")
                    if expected != "10000":
                        offer, = db.execute("SELECT webos_credit.public_offer()").fetchone()
                        if not offer or offer.get("nextWelcome") != expected:
                            raise LedgerError("Refresh and review the available signup terms.")
                    db.execute("SELECT set_config('webos_credit.reviewed_welcome',%s,true)", (expected,))
                    value, = db.execute("SELECT webos_credit.publish_offer(%s,%s,%s,%s,%s,%s)",
                        (principal.sub, sid, reference, previous, request["periods"], request["recoveryDays"])).fetchone()
                elif request.get("operation") in ("refill", "refill-receipt"):
                    if not self.refills:
                        raise LedgerError("Sponsored refills are unavailable.")
                    value, = db.execute("SELECT webos_ledger.refill_command(%s,%s,%s)",
                                        (principal.sub, sid, Jsonb(request))).fetchone()
                else:
                    value, = db.execute("SELECT webos_ledger.account_command(%s,%s,%s,%s)",
                                        (principal.sub, sid, Jsonb(request), self.transfers)).fetchone()
                if self.party_wallets and op == "statement" and not request.get("treasury", False):
                    value["organizationWallets"] = True
                if self.period_statements and op in ("statement", "party-statement"):
                    value["periodStatements"] = True
                if self.refills and request.get("operation") == "statement" and request.get("treasury") is True:
                    value["sponsoredRefills"] = True
                if self.intro_offers and request.get("operation") == "statement" and request.get("treasury") is True:
                    value["introOffer"], = db.execute("SELECT webos_credit.public_offer()").fetchone()
                if self.account_timing and request.get("operation") == "statement" and not request.get("treasury", False):
                    renewal_funds = None
                    if "renewalSponsor" not in value:
                        renewal_funds = int(value["available"]) + int(value.get("protectedForRenewal", "0"))
                    value["accountTiming"] = self.account_timing(principal.sub, available=renewal_funds)
                return value
        except psycopg.Error as error:
            if request.get("operation") == "period-statement" and error.sqlstate == "42501":
                raise party_wallets.PartyWalletError(403, error.diag.message_primary) from None
            if isinstance(request.get("operation"), str) and request["operation"] in party_wallets.REQUIRED:
                if error.sqlstate in ("WB409", "WB422", "42501"):
                    status = {"WB409": 409, "WB422": 422, "42501": 403}[error.sqlstate]
                    raise party_wallets.PartyWalletError(status, error.diag.message_primary) from None
                if error.sqlstate == "23505":
                    raise party_wallets.PartyWalletError(409, "This reference belongs to a different action.") from None
            if error.sqlstate in ("P4803", "P4804"):
                kind = InsufficientCredits if error.sqlstate == "P4803" else RetiredAccount
                raise kind(error.diag.message_primary) from None
            if error.sqlstate in ("P4801", "P4802"):
                message = error.diag.message_primary
                if request.get("operation") == "transfer" and error.sqlstate == "P4802":
                    return {"status": "declined", "message": message}
                raise LedgerError(message) from None
            raise

    @staticmethod
    def period_parameters(request):
        if (set(request) != {"resource", "operation", "business", "treasury", "from", "until", "after"}
                or request["resource"] != "ledger" or type(request["treasury"]) is not bool
                or type(request["from"]) is not int or type(request["until"]) is not int
                or not 0 <= request["from"] < request["until"] <= 253402300799):
            raise LedgerError("Choose a valid statement period.")
        business = request["business"]
        if business is not None:
            try:
                parsed = uuid.UUID(business)
                if str(parsed) != business:
                    raise ValueError
            except (AttributeError, TypeError, ValueError):
                raise LedgerError("Choose a valid organization wallet.") from None
            business = parsed
        after = request["after"]
        if after is None:
            return business, request["treasury"], request["from"], request["until"], None, None, None
        if (not isinstance(after, dict) or set(after) != {"at", "operation", "row"} or type(after["at"]) is not int
                or not request["from"] <= after["at"] < request["until"]
                or not isinstance(after["operation"], str) or not after["operation"].isascii()
                or not after["operation"].isdecimal() or not 1 <= len(after["operation"]) <= 19
                or not 1 <= int(after["operation"]) < 2**63
                or not isinstance(after["row"], str) or not 1 <= len(after["row"]) <= 50):
            raise LedgerError("Choose a valid statement page.")
        return business, request["treasury"], request["from"], request["until"], after["at"], int(after["operation"]), after["row"]
