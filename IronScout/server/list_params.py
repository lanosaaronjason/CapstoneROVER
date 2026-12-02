"""
list_params.py — query-string checks for the Missions and Reports lists
=======================================================================
Pure functions (no Flask, no DB) so every rule can be unit tested.

Bad values used to be dropped silently: ?from=2026-13-40 showed every
mission as if no date had been given, so the operator believed the list
was filtered when it was not. Now each bad value is reported by name and
the page answers 400, with the filter bar still on screen to fix it.
"""

import datetime
import re

MAX_PER_PAGE   = 100     # cap so ?per_page=1000000 cannot load the whole table
MAX_SEARCH_LEN = 100
SORTS          = ('newest', 'oldest')
FOUND_VALUES   = ('yes', 'no')

# Exact form only. date.fromisoformat() also takes '20261130' and
# '2026-W48-1' on Python 3.11+, which a date input never sends.
_DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def _parse_date(text):
    """date, or None if text is not a real YYYY-MM-DD date."""
    if not isinstance(text, str) or not _DATE_RE.fullmatch(text):
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def _parse_positive_int(text):
    """int >= 1, or None. Only plain digits: int() would also accept
    ' 7', '+7' and '7_000'."""
    if not isinstance(text, str) or not text.isdigit() or not text.isascii():
        return None
    value = int(text)
    return value if value >= 1 else None


def parse_list_args(args, default_per_page, statuses=(), allow_found=False):
    """Check a Missions/Reports query string.

    args             : mapping of query parameters (request.args)
    default_per_page : page size when per_page is not given
    statuses         : allowed values of `status`; empty = the page has no
                       status filter and the parameter is ignored
    allow_found      : whether the page has the "with/without detections"
                       filter; if not, `found` is ignored

    Returns (values, errors). values always holds usable entries for the
    form (a bad entry is reset to its default); errors is a list of
    messages, empty when every parameter was valid. An empty parameter
    counts as not given, like an empty form field.
    """
    def get(name):
        value = args.get(name)
        return value.strip() if isinstance(value, str) else ''

    errors = []
    values = {
        'q': get('q')[:MAX_SEARCH_LEN],
        'status': '', 'from': '', 'to': '', 'sort': 'newest', 'found': '',
        'page': 1, 'per_page': default_per_page,
    }

    status = get('status')
    if statuses and status:
        if status in statuses:
            values['status'] = status
        else:
            errors.append(f"Unknown status '{status[:20]}'. Use one of: {', '.join(statuses)}.")

    dates = {}
    for name, label in (('from', 'From'), ('to', 'To')):
        text = get(name)
        if not text:
            continue
        d = _parse_date(text)
        if d is None:
            errors.append(f"'{label}' date '{text[:20]}' is not a valid date. Use YYYY-MM-DD.")
        else:
            dates[name] = d
            values[name] = d.isoformat()
    if 'from' in dates and 'to' in dates and dates['from'] > dates['to']:
        errors.append(f"'From' date ({values['from']}) is after 'To' date ({values['to']}).")
        values['from'] = values['to'] = ''

    sort = get('sort')
    if sort:
        if sort in SORTS:
            values['sort'] = sort
        else:
            errors.append(f"Unknown sort '{sort[:20]}'. Use 'newest' or 'oldest'.")

    found = get('found')
    if allow_found and found:
        if found in FOUND_VALUES:
            values['found'] = found
        else:
            errors.append(f"Unknown detections filter '{found[:20]}'. Use 'yes' or 'no'.")

    for name, label in (('page', 'Page'), ('per_page', 'Page size')):
        text = get(name)
        if not text:
            continue
        n = _parse_positive_int(text)
        if n is None:
            errors.append(f"{label} '{text[:20]}' must be a whole number of 1 or more.")
        else:
            values[name] = n
    # Capped rather than refused: a too-big page size is still a clear
    # request, it just gets the largest page the server allows.
    values['per_page'] = min(values['per_page'], MAX_PER_PAGE)

    return values, errors
