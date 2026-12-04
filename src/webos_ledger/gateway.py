"""Dispatch signed WebOS operations to the ledger."""

from .ledger import SUPPLY, TRANSFER_FEE, LedgerError, account_subject, credit_amount

FIELDS = {
    "statement": (set(), {"before", "limit", "treasury"}),
    "recipient": ({"username"}, set()),
    "grant": ({"reference", "target", "amount"}, set()),
    "refill": ({"reference", "target", "amount", "purpose"}, set()),
    "refill-receipt": ({"reference"}, set()),
    "transfer": ({"reference", "target", "amount"}, {"fee"}),
    "transfer-receipt": ({"reference"}, set()),
    "reverse": ({"reference"}, set()),
}


def requested_amount(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 19 or not value.isascii() or not value.isdecimal():
        raise LedgerError("Use a positive whole-credit amount.")
    return credit_amount(int(value))


class LedgerGateway:
    def __init__(self, ledger, active_subject, active_session, account_timing=None, find_recipient=None, *, transfers=False):
        self.ledger = ledger
        self.active_subject = active_subject
        self.active_session = active_session
        self.account_timing = account_timing
        self.find_recipient = find_recipient
        self.transfers = transfers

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
                statement["sponsoredRefills"] = True
            elif self.transfers:
                statement.update(transferMinimum="1", transferFee=str(TRANSFER_FEE))
            return statement
        if op == "transfer-receipt":
            return self.ledger.transfer_receipt(actor, request["reference"])
        if op == "transfer":
            if not self.transfers:
                raise LedgerError("Account transfers are unavailable.")
            try:
                target = account_subject(request["target"])
                return self.ledger.transfer(
                    actor, request["reference"], target, requested_amount(request["amount"]),
                    accepted_fee=TRANSFER_FEE if request.get("fee") == str(TRANSFER_FEE) else None,
                    recipient_active=self.active_subject(target),
                )
            except LedgerError as error:
                return {"status": "declined", "message": str(error)}
        if op == "recipient":
            if not self.transfers and not self.ledger.is_operator(actor):
                raise LedgerError("Treasury permission is required.")
            username = request["username"]
            if self.find_recipient is None or not isinstance(username, str) or not 1 <= len(username) <= 64:
                raise LedgerError("Enter an account username.")
            target = self.find_recipient(username.lower())
            if target is None:
                raise LedgerError("No active account has that username.")
            return {"subject": target}
        if not self.ledger.is_operator(actor):
            raise LedgerError("Treasury permission is required.")
        if op == "reverse":
            return self.ledger.reverse(actor, request["reference"])
        if op == "refill-receipt":
            return self.ledger.refill_receipt(actor, request["reference"])
        target = account_subject(request["target"])
        if op == "refill":
            return self.ledger.refill(actor, request["reference"], target, requested_amount(request["amount"]),
                                     request["purpose"], recipient_active=self.active_subject(target))
        if not self.active_subject(target):
            raise LedgerError("That credit account is unavailable.")
        return self.ledger.grant(actor, request["reference"], target, requested_amount(request["amount"]))
