"""Run on the qualified synthetic gateway with separate issuer, management and Ledger services."""

import json
import os
import secrets
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace


@unittest.skipUnless(os.getenv("WEBOS_TEST_LEDGER_SERVICE"), "requires the synthetic PostgreSQL ledger")
class PostgresGatewayTests(unittest.TestCase):
    def test_concurrent_transfers_and_revoked_actor(self):
        import psycopg
        from cryptography.hazmat.primitives.asymmetric import ec
        from webos_accounts import Config, jose
        from webos_accounts.postgres import PostgresAccountsService
        from webos_ledger import LedgerError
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
            os.environ["WEBOS_TEST_LEDGER_SERVICE"], origin, jose.thumbprint(issuer.jwk), transfers=True
        )

        def identify(name, password, operation):
            key = jose.public_jwk(ec.generate_private_key(ec.SECP256R1()))
            session = issuer.enter(
                dict(operation=operation, username=name, password=password), key, "/api/v1/auth"
            )
            identity = session["identity"]
            return SimpleNamespace(kind=identity["kind"], sub=identity["sub"], sid=identity["sid"])

        def request(actor, operation, **fields):
            return gateway.dispatch(actor, {"resource": "ledger", "operation": operation, **fields})

        owner = json.loads(Path(os.environ["WEBOS_TEST_LEDGER_OWNER"]).read_text())
        operator = identify(owner["username"], owner["password"], "signin")

        def identity():
            return identify("qalgr" + secrets.token_hex(6), secrets.token_urlsafe(18), "register")

        sender, first, second = identity(), identity(), identity()
        reference = secrets.token_hex(16)
        request(operator, "grant", target=sender.sub, amount="30000", reference=reference)
        gates = threading.Barrier(2)

        def transfer(recipient):
            gates.wait(timeout=5)
            return request(sender, "transfer", target=recipient.sub, amount="20000", reference=recipient.sid)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(transfer, (first, second)))
        self.assertCountEqual([row["status"] for row in results], ["posted", "declined"])
        self.assertEqual(request(sender, "statement")["balance"], "10000")
        self.assertCountEqual([request(p, "statement")["balance"] for p in (first, second)], ["20000", "0"])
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
