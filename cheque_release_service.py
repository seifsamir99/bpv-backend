"""
Cheque Release tracker: one month's PDC + CDC cheques, each with a
"released" switch meaning the money has already left the bank.

Only the manager (the one person with access to the bank account) flips the
switch, through a token link on the public bpv-checkin app
(/cheques/<token>). The office sees the same month read-only on
bpv-frontend's /cheque-release. See directives/cheque_release.md.

The flag is deliberately SEPARATE from pdc_status / cdc_status (the PDC page's
"Released / Not Released" and the CDC page's "Cleared / Pending"): flipping it
here changes nothing on those pages, and they change nothing here.

The cheque list is built here, server-side, because the manager's page cannot
call the unauthenticated office endpoints the PDC/CDC pages build theirs from.
It follows the same rules as those pages:
  * PDC/CDC = the voucher's type (bpv_line_items.type of its first line, as
    new_bpv_service._group_to_vouchers reads it).
  * Lines with a cheque number AND a cheque date only; lines sharing a cheque
    number within one voucher are one cheque, amounts summed
    (bpv-frontend/src/utils/pdcList.js).
  * Manual PDCs (manual_pdc) are added; a BPV PDC with the same cheque number
    wins (pdcList.js step 5).
  * Cheques hidden from the trackers ('hidden:<bpv>:<cheque>' in
    pdc_status / cdc_status, bpv-frontend/src/utils/chequeDelete.js) are left
    out.
  * The month is the CHEQUE date, read by parse_cheque_date below.

Two differences, both on purpose: CDC lines are grouped per cheque like PDC
lines (the CDC page lists each line separately), and two different BPVs that
reuse a cheque number stay two cheques (the PDC page collapses them, which
would hide one from the manager). Manual CDCs live only in a browser's
localStorage on the CDC page, so they cannot appear here.

The release flag is keyed (kind, bpv_no, cheque_no), not by line-item id:
editing a BPV deletes and re-inserts its lines, and the flag must survive.
"""

import hmac
import secrets
from datetime import date

import db

LINK_PURPOSE = 'cheque_release'
KINDS = ('PDC', 'CDC')
MANUAL_PREFIX = 'manual:'


def _norm(v):
    return str(v if v is not None else '').strip()


def _to_float(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_cheque_date(text):
    """Read a stored cheque date the way the PDC and CDC month views do.

    Keep in step with parseChequeDate in bpv-frontend/src/utils/chequeDate.js
    and read_as_frontend in execution/fix_cheque_date_format.py: three
    slash-separated numbers, day-first only when the first is over 12,
    otherwise month-first. Returns a date, or None when it cannot be read.
    """
    parts = _norm(text).split('/')
    if len(parts) != 3:
        return None
    try:
        first, second, year = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    day, month = (first, second) if first > 12 else (second, first)
    try:
        return date(year, month, day)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Building the list
# ---------------------------------------------------------------------------

def _all_cheques():
    """Every PDC and CDC cheque the trackers show, before the month filter."""
    lines = db.q("""SELECT bpv_no, type, company, cheque_no, cheque_date,
                           description, debit
                    FROM bpv_line_items ORDER BY id""")

    # The voucher's type is its first line's (as _group_to_vouchers reads it)
    voucher_type = {}
    for r in lines:
        voucher_type.setdefault(_norm(r['bpv_no']), _norm(r['type']) or 'PDC')

    cheques = {}  # (kind, bpv_no, cheque_no) -> cheque
    for r in lines:
        bpv_no, cheque_no = _norm(r['bpv_no']), _norm(r['cheque_no'])
        if not bpv_no or not cheque_no or not _norm(r['cheque_date']):
            continue
        kind = voucher_type[bpv_no].upper()
        if kind not in KINDS:
            continue
        key = (kind, bpv_no, cheque_no)
        if key in cheques:
            cheques[key]['amount'] += _to_float(r['debit'])
            continue
        cheques[key] = {
            'kind': kind,
            'bpvNo': bpv_no,
            'company': _norm(r['company']),
            'chequeNo': cheque_no,
            'chequeDate': _norm(r['cheque_date']),
            'amount': _to_float(r['debit']),
            'description': _norm(r['description']),
            'source': 'bpv',
        }

    bpv_pdc_numbers = {c['chequeNo'] for c in cheques.values() if c['kind'] == 'PDC'}
    for r in db.q("SELECT id, company, cheque_no, cheque_date, amount, description "
                  "FROM manual_pdc ORDER BY id"):
        cheque_no = _norm(r['cheque_no'])
        if not cheque_no or not _norm(r['cheque_date']) or cheque_no in bpv_pdc_numbers:
            continue
        bpv_no = f"{MANUAL_PREFIX}{r['id']}"
        cheques[('PDC', bpv_no, cheque_no)] = {
            'kind': 'PDC',
            'bpvNo': bpv_no,
            'company': _norm(r['company']),
            'chequeNo': cheque_no,
            'chequeDate': _norm(r['cheque_date']),
            'amount': _to_float(r['amount']),
            'description': _norm(r['description']),
            'source': 'manual',
        }

    hidden = {
        'PDC': {r['cheque_no'] for r in db.q(
            "SELECT cheque_no FROM pdc_status WHERE status = 'Hidden'")},
        'CDC': {r['cheque_no'] for r in db.q(
            "SELECT cheque_no FROM cdc_status WHERE status = 'Hidden'")},
    }

    def is_hidden(c):
        # Manual PDCs have no BPV number on the PDC page, so their key is
        # 'hidden::<cheque>' there (chequeDelete.hiddenKey('', chequeNo)).
        bpv_part = '' if c['source'] == 'manual' else c['bpvNo']
        return f"hidden:{bpv_part}:{c['chequeNo']}" in hidden[c['kind']]

    return [c for c in cheques.values() if not is_hidden(c)]


def _release_map():
    rows = db.q("SELECT kind, bpv_no, cheque_no, released, released_at FROM cheque_release")
    return {(r['kind'], r['bpv_no'], r['cheque_no']): r for r in rows}


def _sort_key(c):
    d = parse_cheque_date(c['chequeDate'])
    return (d or date.max, c['company'].lower(), c['chequeNo'])


def build_month(year, month0):
    """The month's cheques by cheque date. month0 is 0-11, like the rest of the API.

    Returns {pdc, cdc, totals}. A cheque whose date cannot be read at all
    belongs to no month and is not listed (the user chose this 2026-12-07).
    """
    year, month = int(year), int(month0) + 1
    if not 1 <= month <= 12:
        raise ValueError('month must be 0-11')

    releases = _release_map()
    out = {'PDC': [], 'CDC': []}
    for c in _all_cheques():
        flag = releases.get((c['kind'], c['bpvNo'], c['chequeNo']))
        c['released'] = bool(flag and flag['released'])
        c['releasedAt'] = (flag['released_at'].isoformat()
                           if flag and flag['released'] and flag['released_at'] else None)
        d = parse_cheque_date(c['chequeDate'])
        if d is not None and d.year == year and d.month == month:
            out[c['kind']].append(c)

    for lst in out.values():
        lst.sort(key=_sort_key)

    in_month = out['PDC'] + out['CDC']
    released = [c for c in in_month if c['released']]
    totals = {
        'count': len(in_month),
        'releasedCount': len(released),
        'amount': round(sum(c['amount'] for c in in_month), 2),
        'releasedAmount': round(sum(c['amount'] for c in released), 2),
    }
    totals['pendingAmount'] = round(totals['amount'] - totals['releasedAmount'], 2)
    totals['pendingCount'] = totals['count'] - totals['releasedCount']

    return {'year': year, 'month': month - 1, 'pdc': out['PDC'], 'cdc': out['CDC'],
            'totals': totals}


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------

def set_released(kind, bpv_no, cheque_no, released):
    """Flip one cheque's release flag. Refuses a cheque the trackers don't show."""
    kind = _norm(kind).upper()
    bpv_no, cheque_no = _norm(bpv_no), _norm(cheque_no)
    if kind not in KINDS:
        raise ValueError('kind must be PDC or CDC')
    exists = any(c['kind'] == kind and c['bpvNo'] == bpv_no and c['chequeNo'] == cheque_no
                 for c in _all_cheques())
    if not exists:
        raise LookupError('Cheque not found')

    row = db.q_one(
        """INSERT INTO cheque_release (kind, bpv_no, cheque_no, released, released_at, updated_at)
           VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() END, now())
           ON CONFLICT (kind, bpv_no, cheque_no) DO UPDATE SET
             released    = EXCLUDED.released,
             -- keep the first release time if it is switched on again
             released_at = CASE WHEN EXCLUDED.released
                                THEN coalesce(cheque_release.released_at, now()) END,
             updated_at  = now()
           RETURNING released, released_at""",
        (kind, bpv_no, cheque_no, bool(released), bool(released)))
    return {
        'kind': kind, 'bpvNo': bpv_no, 'chequeNo': cheque_no,
        'released': row['released'],
        'releasedAt': row['released_at'].isoformat() if row['released_at'] else None,
    }


# ---------------------------------------------------------------------------
# The manager's link
# ---------------------------------------------------------------------------

def _new_token():
    """8 characters (48 random bits): short enough to read out or type, far
    too many to guess. The link is /c/<token> on bpv-checkin."""
    return secrets.token_urlsafe(6)


def get_or_create_link():
    """The current token for the manager's link, created on first use."""
    db.execute("""INSERT INTO public_links (purpose, token) VALUES (%s, %s)
                  ON CONFLICT (purpose) DO NOTHING""",
               (LINK_PURPOSE, _new_token()))
    return db.q_one("SELECT token FROM public_links WHERE purpose = %s",
                    (LINK_PURPOSE,))['token']


def reset_link():
    """Issue a new token; the old link stops working immediately."""
    token = _new_token()
    db.execute("""INSERT INTO public_links (purpose, token, created_at) VALUES (%s, %s, now())
                  ON CONFLICT (purpose) DO UPDATE SET token = EXCLUDED.token,
                                                      created_at = now()""",
               (LINK_PURPOSE, token))
    return token


def token_ok(token):
    row = db.q_one("SELECT token FROM public_links WHERE purpose = %s", (LINK_PURPOSE,))
    return bool(row and token and hmac.compare_digest(str(row['token']), str(token)))
