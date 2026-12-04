from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from uuid import UUID

from webos_ledger import InsufficientCredits, Ledger, LedgerError, SUPPLY
from webos_ledger.gateway import LedgerGateway
from webos_ledger.ledger import OPERATIONS

OWNER, USER, OTHER = ("user:" + str(UUID(int=n)) for n in range(1, 4))


class LedgerTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "ledger"
        self.ledger = Ledger(self.directory, create=True)
        self.ledger.initialize(OWNER)

    def test_initialization_and_retry_keep_the_exact_supply(self):
        issuance = self.ledger.initialize(OWNER)
        self.assertEqual(issuance["amount"], "9000000000000000000")
        self.ledger.signup(USER)
        self.ledger.signup(USER)
        with self.assertRaises(LedgerError):
            self.ledger.initialize(OTHER)
        reopened = Ledger(self.directory)
        self.assertEqual(reopened.statement(OWNER, treasury=True)["balance"], str(SUPPLY - 10_000))
        self.assertEqual(reopened.statement(OWNER)["balance"], "0")
        self.assertEqual(reopened.statement(USER)["trial"], "10000")
        self.assertEqual(len(reopened.statement(USER)["entries"]), 1)

    def test_exact_balance_when_the_full_treasury_supply_moves(self):
        self.ledger.grant(OWNER, "all-credits", USER, SUPPLY)
        self.assertEqual(self.ledger.statement(USER)["available"], "9000000000000000000")
        self.assertEqual(self.ledger.statement(OWNER, treasury=True)["available"], "0")
        self.ledger.reserve("full-balance", USER, SUPPLY, "Exercise the SQLite integer limit")
        self.ledger.settle("full-balance", USER)
        self.assertEqual(self.ledger.statement(OWNER, treasury=True)["available"], "9000000000000000000")

    def test_sponsored_refill_retries_and_stays_in_trial(self):
        self.ledger.signup(USER)
        self.ledger.grant(OWNER, "one-earned", USER, 1)
        receipt = self.ledger.refill(OWNER, "class-two", USER, 10000, "Next class")
        self.assertEqual(self.ledger.refill(OWNER, "class-two", USER, 10000, "Next class", recipient_active=False), receipt)
        self.assertEqual(Ledger(self.directory).refill_receipt(OWNER, "class-two"), receipt)
        for who, target, amount, purpose in [(USER, USER, 10000, "Next class"), (OWNER, OTHER, 10000, "Next class"),
                                            (OWNER, USER, 9999, "Next class"), (OWNER, USER, 10000, "New purpose")]:
            with self.assertRaises(LedgerError):
                self.ledger.refill(who, "class-two", target, amount, purpose)
        self.assertEqual((receipt["authorizedBy"], receipt["beneficiary"], receipt["bucket"], receipt["source"]),
                         (OWNER, USER, "trial", "treasury"))
        self.assertEqual(self.ledger.statement(USER)["trial"], "20000")
        self.assertEqual(self.ledger.statement(USER)["transferable"], "1")
        with self.assertRaises(InsufficientCredits):
            self.ledger.transfer(USER, "pool", OTHER, 1, accepted_fee=10000)
        self.assertEqual(self.ledger.statement(USER)["entries"][0]["purpose"], "Next class")
        self.ledger.refill(OWNER, "class-three", USER, 10000, "Next class")
        self.assertEqual(self.ledger.statement(USER)["trial"], "30000")

    def test_treasury_permission_and_reference_binding(self):
        with self.assertRaises(LedgerError):
            self.ledger.grant(USER, "ref", USER, 1)
        with self.assertRaises(LedgerError):
            self.ledger.statement(USER, treasury=True)
        self.ledger.grant(OWNER, "ref", USER, 1)
        self.ledger.grant(OWNER, "ref", USER, 1)
        with self.assertRaises(LedgerError):
            self.ledger.grant(OWNER, "ref", OTHER, 1)
        self.assertEqual(self.ledger.statement(USER)["balance"], "1")
        self.assertEqual(self.ledger.statement(OTHER)["entries"], [])

    def test_fee_is_paid_from_available_regular_funds_and_all_three_statements_match(self):
        self.ledger.signup(USER)
        self.ledger.grant(OWNER, "fund", USER, 30_000)
        with self.assertRaisesRegex(LedgerError, "different account"):
            self.ledger.transfer(USER, "self", USER, 20_000, accepted_fee=10_000)
        self.ledger.reserve("gpu:pending", USER, 10_001, "Test regular held credit")
        self.assertEqual(self.ledger.statement(USER)["transferable"], "29999")
        with self.assertRaises(InsufficientCredits):
            self.ledger.transfer(USER, "fund", OTHER, 20_000, accepted_fee=10_000)
        self.assertEqual(self.ledger.transfer_receipt(USER, "fund"), {"status": "unposted"})
        self.ledger.release("gpu:pending", USER)
        treasury = self.ledger.statement(OWNER, treasury=True)
        transfer = self.ledger.transfer(USER, "send", OTHER, 20_000, accepted_fee=10_000)
        self.assertEqual((transfer["fee"], transfer["totalDebit"], transfer["sender"], transfer["recipient"]),
                         ("10000", "30000", USER, OTHER))
        self.assertEqual(self.ledger.transfer(USER, "send", OTHER, 20_000, recipient_active=False), transfer)
        self.assertEqual(Ledger(self.directory).transfer_receipt(USER, "send"), transfer)
        with self.assertRaisesRegex(LedgerError, "different recipient"):
            self.ledger.transfer(USER, "send", OWNER, 20_000)
        with self.assertRaisesRegex(LedgerError, "different work"):
            self.ledger.transfer(USER, "send", OTHER, 19_999, accepted_fee=10_000)
        self.assertEqual(self.ledger.statement(USER)["available"], "10000")
        self.assertEqual(self.ledger.statement(OTHER)["available"], "20000")
        self.assertEqual(int(self.ledger.statement(OWNER, treasury=True)["balance"]), int(treasury["balance"]) + 10_000)
        for member, delta, label in ((USER, "-30000", "Transfer sent"), (OTHER, "20000", "Transfer received"),
                                     (OWNER, "10000", "Transfer fee received")):
            entry = self.ledger.statement(member, treasury=member == OWNER, limit=1)["entries"][0]
            self.assertEqual((entry["reference"], entry["delta"], entry["description"]),
                             (transfer["reference"], delta, label))
        self.assertEqual(self.ledger.statement(OWNER)["entries"], [])

    def test_two_transfers_cannot_spend_the_same_regular_credits(self):
        self.ledger.grant(OWNER, "fund", USER, 10_000)
        self.ledger.signup(USER)
        with self.assertRaises(InsufficientCredits):
            self.ledger.transfer(USER, "short", OTHER, 1, accepted_fee=10_000)
        self.ledger.grant(OWNER, "last-credit", USER, 1)
        barrier = Barrier(2)

        def transfer(reference):
            barrier.wait(timeout=5)
            try:
                return self.ledger.transfer(USER, reference, OTHER, 1, accepted_fee=10_000)
            except InsufficientCredits:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sum(bool(result) for result in workers.map(transfer, ("a", "b"))), 1)
        self.assertEqual(self.ledger.statement(OTHER)["available"], "1")
        self.assertEqual(self.ledger.statement(USER)["transferable"], "0")
        self.assertEqual(self.ledger.statement(USER)["available"], "10000")
        self.assertEqual(len([row for row in self.ledger.statement(OWNER, treasury=True)["entries"]
                              if row["kind"] == "transfer"]), 1)

    def test_transfer_schema_upgrades_a_ledger_with_history_and_live_holds(self):
        # Form a legacy database with the exact former operations constraint.
        with self.ledger.connection(write=True) as db:
            db.execute("DELETE FROM movements")
            db.execute("DELETE FROM operations")
            db.execute("DELETE FROM wallets")
            db.execute("DELETE FROM treasury")
            db.execute("DROP TABLE operations")
            db.execute(OPERATIONS.replace(", 'transfer'", "", 1))
        self.ledger.initialize(OWNER)
        self.ledger.grant(OWNER, "fund", USER, 25_000)
        self.ledger.reserve("gpu:charged", USER, 1, "GPU image")
        self.ledger.settle("gpu:charged", USER)
        self.ledger.reverse(OWNER, "gpu:charged")
        self.ledger.reserve("gpu:pending", USER, 1, "GPU text")
        before = self.ledger.statement(USER)
        self.ledger.install_transfers()
        self.ledger.install_transfers()
        self.assertEqual(self.ledger.statement(USER), before)
        with self.ledger.connection() as db:
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
        self.ledger.settle("gpu:pending", USER)
        self.ledger.transfer(USER, "migrated", OTHER, 10_000, accepted_fee=10_000)
        self.assertEqual(self.ledger.statement(USER)["available"], "4999")

    def test_transfer_gateway_uses_the_signed_sender_and_checks_active_recipient(self):
        gateway = LedgerGateway(self.ledger, lambda target: target == OTHER, lambda *_: True,
                                find_recipient=lambda name: OTHER if name == "other" else None, transfers=True)
        member = SimpleNamespace(kind="registered", sub=USER, sid="session")
        self.ledger.grant(OWNER, "fund", USER, 30_000)
        self.assertEqual(gateway.dispatch(member, {"resource": "ledger", "operation": "recipient", "username": "Other"}),
                         {"subject": OTHER})
        transfer = {"resource": "ledger", "operation": "transfer", "reference": "id", "amount": "20000"}
        with self.assertRaises(LedgerError):
            gateway.dispatch(member, {**transfer, "target": OTHER, "sender": OWNER})
        self.assertEqual(gateway.dispatch(member, {**transfer, "target": OWNER})["status"], "declined")
        self.assertEqual(gateway.dispatch(member, {**transfer, "target": OTHER})["status"], "declined")
        self.assertEqual(gateway.dispatch(member, {**transfer, "target": OTHER, "fee": "0"})["status"], "declined")
        receipt = gateway.dispatch(member, {**transfer, "target": OTHER, "fee": "10000"})
        self.assertEqual(receipt["status"], "posted")
        gateway.transfers = False
        with self.assertRaises(LedgerError):
            gateway.dispatch(member, {**transfer, "target": OTHER})
        self.assertEqual(gateway.dispatch(member, {"resource": "ledger", "operation": "statement"})["entries"][0]["delta"], "-30000")
        self.assertEqual(gateway.dispatch(member, {"resource": "ledger", "operation": "transfer-receipt", "reference": "id"}), receipt)

    def test_concurrent_reservations_cannot_spend_the_same_credit(self):
        self.ledger.grant(OWNER, "grant", USER, 1)
        barrier = Barrier(2)

        def reserve(request):
            ledger = Ledger(self.directory)
            barrier.wait(timeout=5)
            try:
                return ledger.reserve(request, USER, 1, "GPU image")["reference"]
            except InsufficientCredits:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(reserve, ["gpu:a", "gpu:b"]))
        successful, = [ref for ref in results if ref]
        self.assertEqual(self.ledger.statement(USER)["held"], "1")
        self.assertEqual(self.ledger.statement(USER)["available"], "0")
        self.ledger.settle(successful, USER)
        self.ledger.reserve(successful, USER, 1, "GPU image")
        self.ledger.settle(successful, USER)
        posted = self.ledger.statement(USER)["entries"]
        self.assertEqual([entry["delta"] for entry in posted], ["-1", "1"])
        self.assertEqual(self.ledger.statement(OWNER, treasury=True)["balance"], str(SUPPLY))

    def test_failed_work_releases_and_reversal_returns_original_buckets(self):
        self.ledger.signup(USER)
        self.ledger.grant(OWNER, "top-up", USER, 1)
        self.ledger.reserve("gpu:failed", USER, 1, "GPU image")
        self.ledger.release("gpu:failed", USER)
        self.ledger.release("gpu:failed", USER)
        with self.assertRaises(LedgerError):
            self.ledger.settle("gpu:failed", USER)
        self.ledger.reserve("large", USER, 10_001, "Combined credits")
        self.ledger.settle("large", USER)
        self.ledger.reverse(OWNER, "large")
        self.ledger.reverse(OWNER, "large")
        statement = self.ledger.statement(USER)
        self.assertEqual(statement["available"], "10001")
        self.assertEqual(statement["trial"], "10000")
        self.assertEqual([entry["kind"] for entry in statement["entries"]].count("reversal"), 1)

    def test_renewal_boundary_and_retirement_have_durable_results(self):
        self.ledger.grant(OWNER, "renew", USER, 200)
        self.ledger.grant(OWNER, "retire", OTHER, 199)
        paid = self.ledger.renew_or_retire(USER, 10_000)
        self.assertEqual(paid["description"], "Four-hour renewal")
        self.assertEqual(Ledger(self.directory).renew_or_retire(USER, 10_000), paid)
        self.assertEqual(self.ledger.statement(USER)["available"], "0")
        self.assertEqual(self.ledger.renew_or_retire(OTHER, 10_000)["kind"], "retire")
        with self.assertRaises(LedgerError):
            self.ledger.grant(OWNER, "late", OTHER, 1)
        self.assertEqual(self.ledger.renew_or_retire(USER, 24_400)["kind"], "retire")

    def test_pending_work_defers_retirement_and_unused_trial_returns(self):
        self.ledger.signup(USER)
        self.ledger.reserve("gpu:pending", USER, 9_999, "Pending work")
        with self.assertRaises(LedgerError):
            self.ledger.renew_or_retire(USER, 10_000)
        self.ledger.settle("gpu:pending", USER)
        self.assertEqual(self.ledger.renew_or_retire(USER, 10_000)["amount"], "1")
        self.assertEqual(self.ledger.statement(OWNER, treasury=True)["balance"], str(SUPPLY))

    def test_paging_and_a_restored_backup_preserve_history(self):
        for i in range(3):
            self.ledger.grant(OWNER, f"grant-{i}", OTHER, 100)
        first = self.ledger.statement(OTHER, limit=2)
        second = self.ledger.statement(OTHER, before=first["nextBefore"], limit=2)
        self.assertEqual([entry["reference"] for entry in first["entries"] + second["entries"]],
                         ["grant:grant-2", "grant:grant-1", "grant:grant-0"])
        restored = self.directory.parent / "restored"
        restored.mkdir(mode=0o700)
        backup = restored / self.ledger.path.name
        with sqlite3.connect(self.ledger.path) as source, sqlite3.connect(backup) as destination:
            source.backup(destination)
        backup.chmod(0o600)
        ledger = Ledger(restored)
        self.assertEqual(ledger.statement(OTHER), self.ledger.statement(OTHER))
        ledger.grant(OWNER, "grant-0", OTHER, 100)
        self.assertEqual(ledger.statement(OTHER)["balance"], "300")
        self.assertEqual(ledger.statement(OWNER, treasury=True)["balance"], str(SUPPLY - 300))

    def test_serving_requires_an_initialized_database(self):
        with self.assertRaises(FileNotFoundError):
            Ledger(self.directory.parent / "missing")
        directory = self.directory.parent / "empty"
        Ledger(directory, create=True)
        with self.assertRaises(LedgerError):
            Ledger(directory)


if __name__ == "__main__":
    unittest.main()
