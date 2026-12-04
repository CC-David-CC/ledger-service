"""Run on the qualified synthetic gateway with separate issuer, management and Ledger services."""

import json
import os
import secrets
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace


@unittest.skipUnless(os.getenv("WEBOS_TEST_LEDGER_SERVICE"), "requires the synthetic PostgreSQL ledger")
class PostgresGatewayTests(unittest.TestCase):
    def setUp(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from webos_accounts import Config, jose
        from webos_accounts.postgres import PostgresAccountsService
        from webos_ledger.postgres import PostgresLedgerGateway

        origin = os.environ["WEBOS_TEST_ORIGIN"]
        self.assertTrue(origin.startswith("http://127.0.0.1:"))
        issuer = PostgresAccountsService(
            Config(
                Path(os.environ["WEBOS_TEST_ISSUER_DIR"]),
                Path(os.environ["WEBOS_TEST_PUBLIC_DIR"]),
                origin=origin,
            ),
            pg_service=os.environ["WEBOS_TEST_DIRECTORY_SERVICE"],
        )
        gateway = PostgresLedgerGateway(
            os.environ["WEBOS_TEST_LEDGER_SERVICE"], origin, jose.thumbprint(issuer.jwk), transfers=True,
            compute_service=os.environ.get("WEBOS_TEST_COMPUTE_SERVICE"),
        )

        def identify(name, password, operation):
            key = jose.public_jwk(ec.generate_private_key(ec.SECP256R1()))
            fields = dict(operation=operation, username=name, password=password)
            if operation == "register" and gateway.intro_offers:
                offer = request(operator, "statement", treasury=True).get("introOffer")
                if offer:
                    fields["signupOffer"] = offer["id"]
            session = issuer.enter(fields, key, "/api/v1/auth")
            identity = session["identity"]
            return SimpleNamespace(kind=identity["kind"], sub=identity["sub"], sid=identity["sid"])

        def request(actor, operation, **fields):
            return gateway.dispatch(actor, {"resource": "ledger", "operation": operation, **fields})

        owner = json.loads(Path(os.environ["WEBOS_TEST_LEDGER_OWNER"]).read_text())
        operator = identify(owner["username"], owner["password"], "signin")

        def identity():
            return identify("qalgr" + secrets.token_hex(6), secrets.token_urlsafe(18), "register")

        self.operator, self.identity, self.request = operator, identity, request
        self.worker = gateway.ledger

    def test_sponsored_refill_and_concurrent_retry(self):
        from webos_ledger import LedgerError
        owner, who, payee = self.operator, self.identity(), self.identity()
        request = self.request
        self.assertTrue(request(owner, "statement", treasury=True)["sponsoredRefills"])
        ref = str(uuid.uuid4())
        terms = dict(reference=ref, amount="10000", purpose="Next class", target=who.sub)
        with self.assertRaises(LedgerError):
            request(who, "refill", **terms)
        with self.assertRaises(LedgerError):
            request(who, "refill-receipt", reference=ref)
        treasury_before = int(request(owner, "statement", treasury=True)["available"])
        wait = threading.Barrier(2)
        def refill(_):
            wait.wait(timeout=5)
            return request(owner, "refill", **terms)
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(refill, range(2))
        self.assertEqual(first, second)
        self.assertEqual(first, request(owner, "refill-receipt", reference=ref))
        self.assertEqual((first["authorizedBy"], first["beneficiary"], first["bucket"], first["source"]),
                         (owner.sub, who.sub, "trial", "treasury"))
        self.assertEqual(int(request(owner, "statement", treasury=True)["available"]), treasury_before-10000)
        for changes in [dict(target=payee.sub), dict(amount="1"), dict(purpose="Changed purpose")]:
            with self.assertRaises(LedgerError):
                request(owner, "refill", **(terms | changes))
        request(owner, "refill", **(terms | {"reference":str(uuid.uuid4())}))
        request(owner, "grant", reference=str(uuid.uuid4()), amount="1", target=who.sub)
        current = request(who, "statement")
        self.assertEqual((current["trial"], current["transferable"]), ("20000", "1"))
        self.assertEqual(current["entries"][1]["purpose"], "Next class")
        self.assertEqual(request(who, "transfer", reference=str(uuid.uuid4()), target=payee.sub, amount="1", fee="10000")["status"], "declined")
        self.assertEqual(request(who, "statement")["balance"], "20001")

    def test_concurrent_transfers_and_revoked_actor(self):
        import psycopg
        from webos_ledger import LedgerError

        operator, request = self.operator, self.request
        sender, first, second = self.identity(), self.identity(), self.identity()
        reference = secrets.token_hex(16)
        request(operator, "grant", target=sender.sub, amount="10001", reference=reference)
        treasury_before = int(request(operator, "statement", treasury=True)["balance"])
        quote = request(sender, "statement")
        self.assertEqual((quote["transferMinimum"], quote["transferFee"]), ("1", "10000"))
        self.assertEqual(request(sender, "transfer", target=first.sub, amount="1", reference=first.sid)["status"], "declined")
        gates = threading.Barrier(2)

        def transfer(recipient):
            gates.wait(timeout=5)
            return request(sender, "transfer", target=recipient.sub, amount="1", fee=quote["transferFee"], reference=recipient.sid)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(transfer, (first, second)))
        self.assertCountEqual([row["status"] for row in results], ["posted", "declined"])
        self.assertEqual(request(sender, "statement")["transferable"], "0")
        self.assertCountEqual([request(p, "statement")["transferable"] for p in (first, second)], ["1", "0"])
        receipt, = [row for row in results if row["status"] == "posted"]
        winner = first if receipt["recipient"] == first.sub else second
        self.assertEqual((receipt["amount"], receipt["fee"], receipt["totalDebit"]), ("1", "10000", "10001"))
        self.assertEqual(request(sender, "transfer-receipt", reference=winner.sid), receipt)
        self.assertEqual(request(sender, "transfer", target=winner.sub, amount="1", reference=winner.sid), receipt)
        self.assertEqual(request(sender, "transfer", target=winner.sub, amount="2", fee="10000", reference=winner.sid)["status"], "declined")
        treasury = request(operator, "statement", treasury=True)
        self.assertEqual(int(treasury["balance"]), treasury_before + 10000)
        self.assertEqual((treasury["entries"][0]["reference"], treasury["entries"][0]["delta"]), (receipt["reference"], "10000"))
        with self.assertRaises(LedgerError):
            request(
                SimpleNamespace(kind="registered", sub=operator.sub, sid=sender.sid),
                "statement",
                treasury=True,
            )
        with psycopg.connect(service=os.environ["WEBOS_TEST_MANAGEMENT_SERVICE"]) as management:
            management.execute(
                "UPDATE webos_identity.account SET disabled=true,generation=generation+1 WHERE subject=%s",
                (sender.sub,),
            )
        with self.assertRaisesRegex(LedgerError, "Sign in"):
            request(sender, "statement")
        with self.assertRaisesRegex(LedgerError, "unavailable"):
            request(operator, "grant", target=sender.sub, amount="30000", reference=reference)
        with psycopg.connect(service=os.environ["WEBOS_TEST_MANAGEMENT_SERVICE"]) as management:
            management.execute(
                "UPDATE webos_identity.account SET disabled=false WHERE subject=%s", (sender.sub,)
            )
        with self.assertRaisesRegex(LedgerError, "Sign in"):
            request(sender, "statement")


    @unittest.skipUnless(os.getenv("WEBOS_TEST_COMPUTE_SERVICE"), "requires a separate worker login")
    def test_competing_compute_holds_and_reconciliation(self):
        import psycopg
        from webos_ledger import InsufficientCredits, LedgerError, RetiredAccount

        actor, other = self.identity(), self.identity()
        labels = ("GPU image request", "GPU LLM request")
        references = ["gpu:" + str(uuid.uuid4()) for _ in range(2)]
        self.request(self.operator, "grant", target=actor.sub, amount="1", reference=str(uuid.uuid4()))
        start = threading.Barrier(2)

        def reserve(reference):
            start.wait(timeout=5)
            try:
                return self.worker.reserve(reference, actor.sub, 1, labels[0])
            except InsufficientCredits:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            accepted = [receipt for receipt in pool.map(reserve, references) if receipt]
        self.assertEqual(len(accepted), 1)
        reference = accepted[0]["reference"]
        unused = next(ref for ref in references if ref != reference)
        self.assertEqual(self.worker.reserve(reference, actor.sub, 1, labels[0]), accepted[0])
        for subject, price, label in [(other.sub, 1, labels[0]), (actor.sub, 2, labels[0]), (actor.sub, 1, labels[1])]:
            with self.assertRaises(LedgerError):
                self.worker.reserve(reference, subject, price, label)
        with self.assertRaises(LedgerError):
            self.worker.release(reference, other.sub)
        with self.assertRaises(LedgerError):
            self.worker.settle("renewal:" + actor.sub + ":1", actor.sub)
        with psycopg.connect(service=os.environ["WEBOS_TEST_MANAGEMENT_SERVICE"]) as db:
            db.execute("UPDATE webos_identity.account SET disabled=true,generation=generation+1 WHERE subject=%s", (actor.sub,))
        with self.assertRaises(RetiredAccount):
            self.worker.reserve(unused, actor.sub, 1, labels[0])
        closed = self.worker.release(reference, actor.sub)
        self.assertEqual(closed["status"], "released")
        self.assertEqual(self.worker.release(reference, actor.sub), closed)
        with self.assertRaises(LedgerError):
            self.worker.settle(reference, actor.sub)
        self.assertEqual(self.worker.statement(actor.sub)["available"], "1")
        worker_service = os.environ["WEBOS_TEST_COMPUTE_SERVICE"]
        with psycopg.connect(service=worker_service) as db:
            allowed = db.execute("""
                SELECT has_function_privilege('webos_ledger.account_command(text,uuid,jsonb,boolean)','EXECUTE'),
                       has_function_privilege('webos_ledger.reserve_charge(text,text,bigint,text)','EXECUTE'),
                       has_table_privilege('webos_ledger.movements','INSERT'),
                       has_schema_privilege('webos_identity','USAGE')
            """).fetchone()
        self.assertEqual(allowed, (False, False, False, False))
