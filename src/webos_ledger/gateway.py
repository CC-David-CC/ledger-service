"""Dispatch signed WebOS operations to the ledger."""

from .ledger import SUPPLY, LedgerError, account_subject, credit_amount

FIELDS = {
    "statement": (set(), {"before", "limit", "treasury"}),
    "recipient": ({"username"}, set()),
    "grant": ({"reference", "target", "amount"}, set()),
    "reverse": ({"reference"}, set()),
}


class LedgerGateway:
    def __init__(self, ledger, active_subject, active_session, account_timing=None, find_recipient=None):
        self.ledger = ledger
        self.active_subject = active_subject
        self.active_session = active_session
        self.account_timing = account_timing
        self.find_recipient = find_recipient

    def dispatch(self, principal, request):
        if principal.kind != "registered" or not self.active_session(principal.sub, principal.sid):
            raise LedgerError("Sign in to use Ledger.")
        op = request.get("operation")
        if not isinstance(op, str) or op not in FIELDS:
            raise LedgerError("Ledger operation unavailable.")
        required, optional = FIELDS[op]
        fields = set(request) - {"resource", "operation"}
        if not required <= fields <= required | optional:
            raise LedgerError("Invalid Ledger request.")
        actor = principal.sub
        if op == "statement":
            statement = self.ledger.statement(
                actor, treasury=request.get("treasury", False),
                before=request.get("before"), limit=request.get("limit", 50),
            )
            if self.account_timing is not None and not request.get("treasury", False):
                statement["accountTiming"] = self.account_timing(actor, available=int(statement["available"]))
            if request.get("treasury", False):
                statement["totalSupply"] = str(SUPPLY)
            return statement
        if not self.ledger.is_operator(actor):
            raise LedgerError("Treasury permission is required.")
        if op == "recipient":
            username = request["username"]
            if self.find_recipient is None or not isinstance(username, str) or not 1 <= len(username) <= 64:
                raise LedgerError("Enter an account username.")
            target = self.find_recipient(username)
            if target is None:
                raise LedgerError("No active account has that username.")
            return {"subject": target}
        if op == "reverse":
            return self.ledger.reverse(actor, request["reference"])
        target = account_subject(request["target"])
        if not self.active_subject(target):
            raise LedgerError("That credit account is unavailable.")
        amount = request["amount"]
        if not isinstance(amount, str) or not 1 <= len(amount) <= 19 or not amount.isascii() or not amount.isdecimal():
            raise LedgerError("Use a positive whole-credit amount.")
        return self.ledger.grant(actor, request["reference"], target, credit_amount(int(amount)))
