"""Validate official iCost URL requests and verify complete readback intents."""
import datetime as dt
from decimal import Decimal, InvalidOperation, localcontext
import os
import re
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from icost_reader import IcostError
from icost_currencies import CURRENCY_DIGITS, currency_code

TEST_ID = '0E5A0000-0000-4000-8000-000000000001'
TEST_NAME = 'Agent CLI 测试'
TIMEZONE = ZoneInfo('Asia/Shanghai')
# iCost 4.7.0 URL handler: outcome XOR 1; transfer setter writes 3, not 2.
RECORD_TYPES = {'expense': 0, 'income': 1, 'transfer': 3}
MAX_RECORD_TAGS = 8


def foreground_env():
    return os.environ.get('ICOST_FOREGROUND', '').strip().lower() in ('1', 'true', 'yes', 'on')


def requested_tag_selectors(options):
    selectors = []
    for value in getattr(options, 'tag', None) or []:
        if not isinstance(value, str) or not value.strip():
            raise IcostError('INVALID_ARGUMENTS', '--tag must be a non-empty tag name or stable ID')
        selectors.append(value.strip())
    tags_csv = getattr(options, 'tags', None)
    if tags_csv is not None:
        parts = [part.strip() for part in tags_csv.split(',')]
        if tags_csv.strip() != '' and any(not part for part in parts):
            raise IcostError('INVALID_ARGUMENTS', '--tags contains an empty item')
        selectors.extend(part for part in parts if part)
    for selector in selectors:
        if '#' in selector:
            raise IcostError('INVALID_TAG_SELECTOR',
                             'Tag titles containing # cannot be expressed in the official URL; use record edit --add-tag')
    return selectors


def resolve_request_tags(context, selectors):
    if not selectors:
        return [], []
    tags = context.get('tags')
    if not isinstance(tags, list):
        raise IcostError('TAG_CONTEXT_MISSING', 'The fresh context has no tags list; refresh the reader')
    ids, names = [], []
    for selector in selectors:
        by_id = [t for t in tags if t.get('id') == selector]
        matches = by_id if by_id else [t for t in tags if t.get('title') == selector]
        if not matches:
            raise IcostError('TAG_NOT_FOUND', f'No tag matches {selector!r}; create it first with `icost tag create`')
        if len(matches) > 1:
            raise IcostError('TAG_AMBIGUOUS', f'Multiple tags match {selector!r}; pass the stable tag ID')
        tag = matches[0]
        if tag.get('archived'):
            raise IcostError('TAG_ARCHIVED', f'Tag {tag.get("title")!r} is archived and cannot be added through the URL; unarchive it first')
        if tag['id'] in ids:
            continue
        ids.append(tag['id'])
        names.append(tag['title'])
    if len(ids) > MAX_RECORD_TAGS:
        raise IcostError('TOO_MANY_TAGS', f'A record may carry at most {MAX_RECORD_TAGS} tags (requested {len(ids)})')
    return ids, names


def request_id(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        raise IcostError('INVALID_REQUEST_ID', 'Use 1–64 ASCII letters, digits, hyphens or underscores')
    return value


def amount_text(value, currency='CNY'):
    code = currency_code(currency)
    digits = CURRENCY_DIGITS[code]
    value = value.strip()
    if len(value) > 60 or not re.fullmatch(r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', value):
        raise IcostError('INVALID_AMOUNT', 'Amount must be positive decimal text, without exponents or separators')
    amount = Decimal(value)
    if amount <= 0:
        raise IcostError('INVALID_AMOUNT', 'Amount must be positive')
    with localcontext() as context:
        context.prec = max(28, len(amount.as_tuple().digits) + digits + 1)
        exact = amount.quantize(Decimal(1).scaleb(-digits))
        if exact != amount:
            raise IcostError('INVALID_AMOUNT', f'{code} requires an exact amount at {digits} fractional digits; rounding is not allowed')
        return format(exact, 'f')


def date_epoch(value):
    if value is None:
        return None
    try:
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            raise ValueError('date format')
        date = dt.date.fromisoformat(value)
    except ValueError as error:
        raise IcostError('INVALID_DATE', 'Expected a valid YYYY-MM-DD date') from error
    return dt.datetime.combine(date, dt.time(), TIMEZONE).timestamp()


DEFAULT_BOOK_ID = 'default'
DEFAULT_BOOK_TITLE = '默认账本'
DEFAULT_BOOK_ALIASES = ('default', '默认账本')


def is_default_book(book):
    return bool(book and (book.get('isBuiltinDefault') or book.get('id') == DEFAULT_BOOK_ID))


def is_default_book_id(book_id):
    return book_id in (None, '', DEFAULT_BOOK_ID)


def same_book_id(a, b):
    if is_default_book_id(a) and is_default_book_id(b):
        return True
    return (a or None) == (b or None)


def synthetic_default_book():
    return {
        'id': DEFAULT_BOOK_ID, 'name': DEFAULT_BOOK_ID, 'title': DEFAULT_BOOK_TITLE,
        'status': 0, 'archived': False, 'currency': None, 'type': 0,
        'iconName': None, 'iconColorHex': None, 'customIconUrl': None, 'iconStyle': 0,
        'isDefault': True, 'isBuiltinDefault': True, 'styleId': None,
        'modifyTp': 0, 'syncStatus': 1, 'timestamp': 0,
    }


def _is_default_selector(selector):
    if not isinstance(selector, str):
        return False
    s = selector.strip()
    return s.casefold() == DEFAULT_BOOK_ID or s == DEFAULT_BOOK_TITLE


def resolve_book_ref(books, selector, *, active_only=True, allow_synthetic=True,
                     not_found_code='NOT_FOUND', ambiguous_code='AMBIGUOUS',
                     not_active_code=None):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Book must be a non-empty name or stable ID')
    pool = [b for b in books if b.get('status') in (0, 1) and not b.get('archived')] if active_only else list(books)
    matches = [b for b in pool if b.get('id') == selector]
    if not matches:
        matches = [b for b in pool if b.get('title') == selector]
    if not matches and _is_default_selector(selector):
        matches = [b for b in pool if b.get('name') == selector or is_default_book(b)]
    elif not matches:
        matches = [b for b in pool if b.get('name') == selector]
    if not matches:
        if active_only:
            inactive_hit = [
                b for b in books
                if b.get('id') == selector or b.get('title') == selector or b.get('name') == selector
                or (_is_default_selector(selector) and is_default_book(b))
            ]
            if inactive_hit:
                code = not_active_code or not_found_code
                msg = (f'Book {selector!r} is archived or inactive' if code != 'NOT_FOUND'
                       else 'No unique active item matches the supplied name or ID')
                raise IcostError(code, msg)
        if allow_synthetic and _is_default_selector(selector):
            return synthetic_default_book()
        msg = ('No unique active item matches the supplied name or ID' if not_found_code == 'NOT_FOUND'
               else f'No active book matches {selector!r}; run `icost books list`')
        raise IcostError(not_found_code, msg)
    if len(matches) > 1:
        msg = ('No unique active item matches the supplied name or ID' if ambiguous_code == 'AMBIGUOUS'
               else f'Multiple books match {selector!r}; pass the stable book ID')
        raise IcostError(ambiguous_code, msg)
    return matches[0]


def resolve(items, selector):
    matches = [item for item in items if item.get('id') == selector]
    if not matches:
        matches = [item for item in items if item.get('title') == selector]
    if len(matches) != 1:
        raise IcostError('NOT_FOUND' if not matches else 'AMBIGUOUS', 'No unique active item matches the supplied name or ID')
    return matches[0]


def active_books(items):
    # ICMutipleBookModel: status 0 and 1 are active; status 2 is soft-deleted.
    return [item for item in items if item.get('status') in (0, 1) and not item.get('archived')]


def active_categories(items, *, include_global=False):
    # ICRecordTypeModelV2: status 0/1 rows can both be active (built-in global rows
    # use status 1, book-local rows use 0 or 1); status 2 is never active.
    return [item for item in items if item.get('status') in (0, 1) and
            not item.get('archived') and not item.get('deleted')]


def categories_for_book(categories, book_id, *, record_type=None, active_only=True):
    out = []
    for item in categories:
        if not same_book_id(item.get('bookId'), book_id):
            continue
        if record_type is not None and item.get('type') != record_type:
            continue
        if active_only:
            if item.get('archived') or item.get('deleted'):
                continue
            if item.get('status') not in (0, 1):
                continue
        out.append(item)
    return out


def canonical(intent):
    import json
    return json.dumps(intent, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def validate_write_options(options):
    kind = getattr(options, 'type', 'expense')
    if kind not in RECORD_TYPES:
        raise IcostError('INVALID_RECORD_TYPE', 'Supported types are expense, income and transfer')
    currency_code(options.currency)
    if not options.book:
        raise IcostError('INVALID_BOOK', 'An explicit book is required')
    request_id(options.request_id)
    if len(options.note) > 2000 or '\0' in options.note:
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')
    date, time = getattr(options, 'date', None), getattr(options, 'time', None)
    date_epoch(date)
    if time and (not date or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', time)):
        raise IcostError('INVALID_TIME', 'HH:mm requires an explicit YYYY-MM-DD date')
    if kind == 'transfer':
        if not date or not time:
            raise IcostError('TRANSFER_DATETIME_REQUIRED',
                             'Transfer requires explicit --date YYYY-MM-DD and --time HH:mm; '
                             'iCost 4.7.0 can save an invalid historical date when omitted')
        if not getattr(options, 'from_account', None) or not getattr(options, 'to_account', None):
            raise IcostError('INVALID_ACCOUNTS', 'Transfer requires --from-account and --to-account')
        if getattr(options, 'account', None) or getattr(options, 'category', None):
            raise IcostError('INVALID_ARGUMENTS', 'Transfer does not accept --account or --category')
    elif not getattr(options, 'category', None) or getattr(options, 'from_account', None) or getattr(options, 'to_account', None):
        raise IcostError('INVALID_ARGUMENTS', 'Income/expense requires --category and cannot use transfer accounts')
    requested_tag_selectors(options)
    return amount_text(options.amount, options.currency)


def marker(options):
    return 'icost-cli:' + options.request_id + ('\n' + options.note if options.note else '')


def embed_request_id(options):
    """Legacy opt-in visible marker (--embed-request-id); off by default since v1.2.4."""
    return bool(getattr(options, 'embed_request_id', False))


def remark_for(options):
    if embed_request_id(options):
        return marker(options)
    return options.note or ''


def legacy_marker(intent):
    note = intent.get('note') or ''
    return 'icost-cli:' + intent['requestId'] + ('\n' + note if note else '')


def allowed_remarks(intent):
    """Remark forms accepted for readback: the current remark and the historical marker."""
    return {intent.get('remark') or '', legacy_marker(intent)}


def uses_embedded_marker(intent):
    """Whether this intent carries the legacy visible icost-cli:<request-id> marker."""
    remark = intent.get('remark') or ''
    return remark.startswith('icost-cli:' + intent['requestId']) and remark == legacy_marker(intent)


def unique_name(selected, all_items, label):
    if not selected.get('title') or sum(row.get('title') == selected['title'] for row in all_items) != 1:
        raise IcostError('AMBIGUOUS', f'Official URL requires a unique {label} name, including inactive names')


def select_account(context, selector, currency, book_id):
    rows = context.get('accounts', [])
    # Asset creation uses status=1; records, books and categories accept active status 0/1.
    account = resolve([row for row in rows if row.get('status') == 1 and
                       not row.get('archived') and not row.get('hidden') and not row.get('noUsedToRecord')], selector)
    unique_name(account, rows, 'account')
    if not isinstance(account.get('id'), str) or not account['id']:
        raise IcostError('INVALID_ACCOUNT', 'Account must have a stable ID')
    if account.get('currency') != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH', 'Account currency must equal the request currency; cross-currency operations are not supported')
    if 'preferBookKey' not in account:
        raise IcostError('ACCOUNT_SCOPE_UNKNOWN', 'Account book scope was not captured; refresh the reader')
    scope = account['preferBookKey']
    if scope not in (None, ''):
        tokens = scope.split(',') if isinstance(scope, str) else []
        allowed = (any(tok in (DEFAULT_BOOK_ID, '') for tok in tokens)
                   if is_default_book_id(book_id) else (book_id in tokens))
        if not isinstance(scope, str) or not allowed:
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the selected book; do not infer the global preference switch')
    return account


def prepare(options, context):
    amount = validate_write_options(options)
    kind = getattr(options, 'type', 'expense')
    currency = currency_code(options.currency)
    book = resolve_book_ref(active_books(context['books']), options.book)
    if not is_default_book(book):
        unique_name(book, context['books'], 'book')
    if (book['id'] == TEST_ID) != (book['title'] == TEST_NAME):
        raise IcostError('WRITE_SCOPE_DENIED', 'Protected test book name and stable ID must still match')
    if not isinstance(book.get('id'), str) or not book['id']:
        raise IcostError('INVALID_BOOK', 'Book must have a stable ID')
    test_book = book['id'] == TEST_ID
    if test_book and currency != 'CNY':
        raise IcostError('WRITE_SCOPE_DENIED', 'Protected PoC book remains CNY-only; select another explicit book')
    if test_book and (kind == 'transfer' or getattr(options, 'account', None)):
        raise IcostError('WRITE_SCOPE_DENIED', 'Protected PoC book stays account-free; asset-affecting requests require another explicit book')
    no_count = test_book or bool(getattr(options, 'no_count', False))
    no_budget = test_book or bool(getattr(options, 'no_budget', False))
    intent = {'action': kind, 'requestId': options.request_id, 'bookId': book['id'], 'book': book['title'],
              'categoryId': None, 'category': None, 'amount': amount, 'currency': currency, 'accountId': None,
              'noCount': no_count, 'noBudget': no_budget, 'note': options.note, 'remark': remark_for(options)}
    parameters = {'amount': amount, 'currency': currency, 'remark': intent['remark'],
                  'noCount': str(int(no_count)), 'noBudget': str(int(no_budget))}
    if not is_default_book(book):
        parameters['book'] = book['title']
    if kind == 'transfer':
        source = select_account(context, options.from_account, currency, book['id'])
        target = select_account(context, options.to_account, currency, book['id'])
        if source['id'] == target['id']:
            raise IcostError('INVALID_ACCOUNTS', 'Transfer accounts must differ')
        intent.update(fromAccountId=source['id'], fromAccount=source['title'],
                      toAccountId=target['id'], toAccount=target['title'], fee='0.00', discount='0.00')
        parameters.update(from_account=source['title'], to_account=target['title'], fee='0', discount='0')
    else:
        candidates = categories_for_book(context['categories'], book['id'], record_type=RECORD_TYPES[kind], active_only=False)
        active = categories_for_book(candidates, book['id'], record_type=RECORD_TYPES[kind], active_only=True)
        category = resolve(active, options.category)
        unique_name(category, candidates, 'category')
        if not isinstance(category.get('id'), str) or not category['id']:
            raise IcostError('INVALID_CATEGORY', 'Category must have a stable ID')
        intent.update(categoryId=category['id'], category=category['title'])
        parameters.update(category=category['title'], account='')
        if getattr(options, 'account', None):
            account = select_account(context, options.account, currency, book['id'])
            intent.update(accountId=account['id'], account=account['title'])
            parameters['account'] = account['title']
    if getattr(options, 'date', None):
        intent['date'] = options.date
        parameters['date'] = options.date.replace('-', '.')
    if getattr(options, 'time', None):
        intent['time'] = options.time
        parameters['time'] = options.time
    tag_selectors = requested_tag_selectors(options)
    if tag_selectors:
        tag_ids, tag_names = resolve_request_tags(context, tag_selectors)
        intent.update(tagIds=tag_ids, tagNames=tag_names)
        parameters['tag'] = '#'.join(tag_names)
    return intent, 'icost://' + kind + '?' + urlencode(parameters, quote_via=quote)


def zero_charge(value):
    if value in ('', None):
        return True
    try:
        amount = Decimal(value)
        return amount.is_finite() and amount == 0
    except (InvalidOperation, TypeError):
        return False


def record_matches_intent(row, intent):
    """Validate one candidate record against the complete authorized intent.

    The remark may equal the current intent remark (a plain --note, or the
    optional embedded marker) or the historical ``icost-cli:<id>\\n<note>``
    marker written by older CLI versions.
    """
    remarks = allowed_remarks(intent)
    try:
        same_amount = Decimal(row['amount']) == Decimal(intent['amount'])
    except (KeyError, TypeError, InvalidOperation):
        same_amount = False
    valid = (same_amount and isinstance(row.get('id'), str) and bool(row['id']) and
             same_book_id(row.get('bookId'), intent['bookId']) and
             (row.get('remark') or '') in remarks and
             row.get('currency') == intent['currency'] and row.get('type') == RECORD_TYPES[intent['action']] and
             row.get('status') in (0, 1) and row.get('noCount') is intent['noCount'] and row.get('noBudget') is intent['noBudget'])
    context = row.get('financialContext') or {}
    if intent['action'] == 'transfer':
        # Legacy undated intents cannot certify the date of a saved transfer.
        valid = (valid and bool(intent.get('date')) and bool(intent.get('time')) and
                 row.get('accountId') in ('', None) and
                 row.get('fromAccountId') == intent['fromAccountId'] and row.get('toAccountId') == intent['toAccountId'] and
                 context.get('transferType') == 0 and
                 zero_charge(context.get('feePrice')) and
                 zero_charge(context.get('discountPrice')))
    else:
        valid = (valid and row.get('categoryId') == intent['categoryId'] and
                 (row.get('accountId') == intent['accountId'] if intent['accountId'] else row.get('accountId') in ('', None)) and
                 row.get('fromAccountId') in ('', None) and row.get('toAccountId') in ('', None))
    if 'tagIds' in intent:
        expected_tags = '#'.join(intent['tagIds'])
        raw_tags = row.get('tagKeys')
        if expected_tags:
            valid = valid and raw_tags == expected_tags
        else:
            valid = valid and raw_tags in (None, '')
    if intent.get('date'):
        try:
            date = dt.datetime.fromtimestamp(row['timestamp'] / 1000, TIMEZONE)
            valid = valid and date.date().isoformat() == intent['date']
            if intent.get('time'):
                valid = valid and date.strftime('%H:%M') == intent['time']
        except (ValueError, TypeError, KeyError, OverflowError):
            valid = False
    if not valid:
        raise IcostError('READBACK_MISMATCH', 'Record does not match the complete authorized intent')
    return row


def matching_record(context, intent):
    rows = context['records']
    count = context.get('matchCount', len(rows))
    if count == 0:
        return None
    if count != 1 or len(rows) != 1:
        raise IcostError('DUPLICATE_RECORDS', 'Multiple active records carry this request identity')
    return record_matches_intent(rows[0], intent)
