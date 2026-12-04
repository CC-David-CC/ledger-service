"""Commands that a signed person can issue for a durable organization wallet."""
from datetime import date, datetime
import re
from uuid import UUID

from .gateway import requested_amount
from .ledger import LedgerError

MANDATE = {'business', 'person', 'since', 'previous', 'reference'}
PAYMENT = {'business', 'target', 'amount', 'purpose'}
REQUIRED = {
    'party-wallets': set(),
    'party-statement': {'business'},
    'party-recipient': {'kind', 'lookup'},
    'party-set-mandate': MANDATE | {'limit', 'expires'},
    'party-end-mandate': MANDATE,
    'party-quote': PAYMENT,
    'party-pay': PAYMENT | {'fee', 'mandate', 'reference'},
    'party-payment-receipt': {'reference'},
}


class PartyWalletError(LedgerError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def validate_uuid(value):
    if isinstance(value, str):
        try:
            if str(UUID(value)) == value:
                return
        except ValueError:
            pass
    raise PartyWalletError(422, 'Use the reference shown by the wallet.')


def validate_subject(value, kinds):
    if isinstance(value, str):
        prefix, _, uid = value.partition(':')
        if prefix in kinds:
            return validate_uuid(uid)
    raise PartyWalletError(422, 'Choose the person or organization that owns this wallet.')


def validate(request):
    op = request['operation']
    required = REQUIRED[op] | {'resource', 'operation'}
    optional = {'before', 'limit'} if op == 'party-statement' else set()
    if request.get('resource') != 'ledger' or not required <= request.keys() <= required | optional:
        raise PartyWalletError(422, 'The wallet action has missing or unexpected fields.')
    for key in ('reference', 'business', 'previous', 'mandate'):
        if key not in request:
            continue
        nullable = key in ('previous', 'mandate') or (key == 'business' and op in ('party-quote', 'party-pay'))
        if request[key] is not None or not nullable:
            validate_uuid(request[key])
    if op == 'party-statement':
        if (type(request.get('limit', 50)) is not int or not 1 <= request.get('limit', 50) <= 200
                or (request.get('before') is not None and
                    (type(request['before']) is not int or not 1 <= request['before'] < 2**53))):
            raise PartyWalletError(422, 'Use a valid statement page.')
    if op == 'party-recipient':
        if request['kind'] == 'organization':
            validate_uuid(request['lookup'])
        elif (request['kind'] != 'person' or not isinstance(request['lookup'], str)
              or not re.fullmatch(r'[a-z][a-z0-9]{2,27}', request['lookup'])):
            raise PartyWalletError(422, 'Enter a registered username or an organization reference.')
    if op in ('party-set-mandate', 'party-end-mandate'):
        validate_subject(request['person'], ('user',))
        try:
            since = request['since']
            if (not isinstance(since, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})', since)):
                raise ValueError
            datetime.fromisoformat(since)
            if op == 'party-set-mandate':
                expires = request['expires']
                if not isinstance(expires, str) or date.fromisoformat(expires).isoformat() != expires:
                    raise ValueError
                requested_amount(request['limit'])
        except (ValueError, TypeError):
            raise PartyWalletError(422, 'Use a positive mandate limit and valid appointment dates.') from None
    if op in ('party-quote', 'party-pay'):
        validate_subject(request['target'], ('user', 'party'))
        purpose = request['purpose']
        if not isinstance(purpose, str) or not 1 <= len(purpose) <= 160 or purpose != purpose.strip():
            raise PartyWalletError(422, 'Enter a payment purpose of up to 160 characters.')
        try:
            requested_amount(request['amount'])
            if op == 'party-pay':
                requested_amount(request['fee'])
        except LedgerError as error:
            raise PartyWalletError(422, str(error)) from None
