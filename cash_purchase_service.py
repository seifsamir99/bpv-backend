"""
Cash Purchases: the company's cash buyer photographs every supplier invoice as he buys.

Why (the user, 2026-12-17): Ahmed Farouk (driver, employee 31) buys site
materials in cash. The office gives him a cheque (a BPV line, "paid toward Ahmed
farouk for materials and he will get bills for same amount"), and sometimes the
manager hands him cash at site with no cheque at all. Every ~20 days he used to
bring a pile of invoices that the office counted by hand, photographed for VAT
and checked against the cheque. Now he sends each invoice from his phone the
moment he gets it, and picks which money it was paid from.

Money sources (cash_sources):
  - 'cheque': a BPV cheque the OFFICE ticked as his float. It cannot be
    detected automatically: his salary cheques carry his name too, and some of
    his float went through Mohammed Hesham (BPV 157, 342). Keyed by
    bpv_no + cheque_no, because BPV edits delete and re-insert line items.
    The amount is copied from BPV when ticked and stays editable: one cheque can
    carry other money too (BPV 342 paid his petty cash AND an advance AND an LPO).
  - 'cash': cash he received at site. HE records it, and it counts at once with
    no office confirmation (the user's decision); the office can fix or delete it.

Balances are derived, never stored: left on a source = its amount - its
invoices; cash still with him = all sources - all his invoices (an invoice with
no source still counts against the total). The figure that counts for an
invoice is `amount`: his typed total until the office corrects it. What the
invoice itself says (inv_total / inv_vat / inv_ex_vat, supplier, TRN, number,
date) is read by Claude in a background thread after upload, never blocks the
upload, and only fills fields that are still empty, so office edits survive a
re-read. It only works where the Anthropic key is valid (Railway).

Staff page (2026-12-21): Mahmoud Ossama, Eng. Nasr and Mohamed Emad send invoices
from their own login (/api/me/invoices), with the same tables. They hold no company
cash: what they paid themselves is owed back to them (spent - given), and the office
records a repayment as cash given. An invoice the supplier handed them is
kind='supplier': filed for the copy and the VAT, never counted as money.

Access: the person's own checkin_token, gated on employees.cash_purchase_enabled
(switched per person on /employees), same as Material Requests. The public side
never sees office notes or the AI's raw output.

Tables: cash_sources, cash_invoices, cash_invoice_photos
(execution/migrate_cash_purchases.py). See directives/cash_purchases.md.
"""
import io
import json
import os
import re
import threading
import zipfile
from datetime import date, datetime

from psycopg2 import Binary

import db

MAX_PHOTOS = 6
DOC_TYPES = ('tax_invoice', 'invoice', 'receipt')
CATEGORIES = ('materials', 'fuel', 'food', 'tools', 'transport', 'other')
MAX_PHOTO_BYTES = 15 * 1024 * 1024
PHOTO_EDGE = 1800
THUMB_EDGE = 240
MAX_AMOUNT = 1_000_000
AI_MODELS = ("claude-opus-4-6", "claude-sonnet-5")   # CLAUDE.md model; Sonnet when Opus stays overloaded


class CashError(ValueError):
    """A refusal the user should see verbatim."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _text(v, limit=300):
    return re.sub(r'\s+', ' ', str(v or '')).strip()[:limit]


def _money(v, *, allow_zero=False, allow_none=False):
    if v is None or (isinstance(v, str) and not v.strip()):
        if allow_none:
            return None
        raise CashError('Type the amount')
    try:
        f = round(float(str(v).replace(',', '').strip()), 2)
    except (TypeError, ValueError):
        raise CashError('The amount is not a number')
    if f < 0 or (f == 0 and not allow_zero):
        raise CashError('The amount must be above 0')
    if f > MAX_AMOUNT:
        raise CashError('The amount is too large')
    return f


def _iso_date(v, *, required=False):
    """YYYY-MM-DD (from the date pickers) -> date, or None."""
    s = str(v or '').strip()
    if not s:
        if required:
            raise CashError('Choose the date')
        return None
    try:
        return datetime.strptime(s[:10], '%Y-%m-%d').date()
    except ValueError:
        raise CashError('Bad date')


def bpv_date(text):
    """Best-effort date from a BPV cheque_date. They are free text in mixed order
    ('12/17/2026', '15/8/2026'): month-first unless the first part can't be a
    month. The office can correct the date on the source afterwards."""
    m = re.match(r'\s*(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})\s*$', str(text or ''))
    if not m:
        return None
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    month, day = (b, a) if a > 12 else (a, b)
    try:
        return date(y, month, day)
    except ValueError:
        try:
            return date(y, b, a)
        except ValueError:
            return None


def _num(v):
    if v is None:
        return None
    f = round(float(v), 2)
    return int(f) if f.is_integer() else f


def _d(v):
    return v.isoformat() if v else ''


def _iso_ts(ts):
    return ts.isoformat() if ts else ''


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

def get_buyer_by_token(token):
    """Who is behind a cash-purchase link, or None (switch off / unknown)."""
    if not token:
        return None
    return db.q_one("""SELECT id, name FROM employees
                       WHERE checkin_token = %s AND cash_purchase_enabled = true""", (token,))


def set_access(employee_id, enabled):
    """Office switches the link on/off for one person. On mints a checkin_token
    if missing (the same token as his other links); off leaves it alone."""
    import time_entries_service as time_log

    employee_id = str(employee_id)
    row = db.q_one("SELECT id, name, checkin_token FROM employees WHERE id = %s", (employee_id,))
    if row is None:
        return None
    token = row['checkin_token']
    if enabled and not token:
        token = time_log.generate_token()
        db.execute("UPDATE employees SET checkin_token = %s WHERE id = %s", (token, employee_id))
    db.execute("UPDATE employees SET cash_purchase_enabled = %s WHERE id = %s",
               (bool(enabled), employee_id))
    return {'employeeId': employee_id, 'name': row['name'],
            'cashPurchaseEnabled': bool(enabled), 'checkinToken': token}


# ---------------------------------------------------------------------------
# Balances (derived)
# ---------------------------------------------------------------------------

def _source_label(s):
    if s['kind'] == 'cheque':
        return f"Cheque {s['cheque_no'] or '-'}" + (f" (BPV {s['bpv_no']})" if s['bpv_no'] else '')
    return f"Cash from {s['given_by'] or 'site'}"


def _sources(employee_id):
    rows = db.q("""SELECT s.*, COALESCE(SUM(i.amount), 0) AS covered, COUNT(i.id) AS n_invoices
                   FROM cash_sources s LEFT JOIN cash_invoices i ON i.source_id = s.id
                   WHERE s.employee_id = %s
                   GROUP BY s.id
                   ORDER BY s.source_date NULLS LAST, s.id""", (str(employee_id),))
    out = []
    for r in rows:
        amount, covered = float(r['amount']), float(r['covered'])
        out.append({
            'id': r['id'], 'kind': r['kind'], 'label': _source_label(r),
            'bpvNo': r['bpv_no'], 'chequeNo': r['cheque_no'],
            'date': _d(r['source_date']), 'givenBy': r['given_by'], 'note': r['note'],
            'addedBy': r['added_by'],
            'amount': _num(amount), 'covered': _num(covered), 'left': _num(amount - covered),
            'invoiceCount': r['n_invoices'],
        })
    return out


def _totals(employee_id, sources):
    given = sum(float(s['amount']) for s in sources)
    spent = float(db.q_one("SELECT COALESCE(SUM(amount), 0) AS t FROM cash_invoices "
                           "WHERE employee_id = %s AND kind <> 'supplier'",
                           (str(employee_id),))['t'])
    return {'given': _num(given), 'spent': _num(spent), 'withHim': _num(given - spent)}


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------

def _photo_ids(invoice_ids):
    out = {}
    if invoice_ids:
        for r in db.q("""SELECT id, invoice_id FROM cash_invoice_photos
                         WHERE invoice_id = ANY(%s) ORDER BY invoice_id, seq, id""", (list(invoice_ids),)):
            out.setdefault(r['invoice_id'], []).append(r['id'])
    return out


def _invoice_rows(employee_id, limit=None):
    sql = """SELECT i.*, s.kind AS s_kind, s.cheque_no AS s_cheque_no, s.bpv_no AS s_bpv_no,
                    s.given_by AS s_given_by
             FROM cash_invoices i LEFT JOIN cash_sources s ON s.id = i.source_id
             WHERE i.employee_id = %s ORDER BY i.created_at DESC, i.id DESC"""
    params = [str(employee_id)]
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return db.q(sql, params)


def _source_label_of(r):
    if r.get('source_id') is None:
        return ''
    return _source_label({'kind': r['s_kind'], 'cheque_no': r['s_cheque_no'],
                          'bpv_no': r['s_bpv_no'], 'given_by': r['s_given_by']})


def _invoice_public(r, photos):
    return {
        'id': r['id'], 'createdAt': _iso_ts(r['created_at']), 'site': r['site'], 'note': r['note'],
        'typedTotal': _num(r['typed_total']), 'amount': _num(r['amount']),
        'supplier': r['supplier'], 'sourceId': r['source_id'], 'sourceLabel': _source_label_of(r),
        'checked': r['checked'], 'photoCount': len(photos),
        'kind': r['kind'], 'paidTo': r['paid_to'], 'purpose': r['purpose'],
    }


def _invoice_office(r, photos, dup_keys):
    inv_total = None if r['inv_total'] is None else float(r['inv_total'])
    ai = r['ai_data'] or {}
    petty = r['kind'] == 'petty'
    key = None if petty else _dup_key(r)
    return {
        **_invoice_public(r, photos),
        'photoIds': photos,
        'supplierTrn': r['supplier_trn'], 'invoiceNo': r['invoice_no'], 'invoiceDate': _d(r['invoice_date']),
        'invExVat': _num(r['inv_ex_vat']), 'invVat': _num(r['inv_vat']), 'invTotal': _num(inv_total),
        'billedTo': ai.get('billedTo', ''), 'isTaxInvoice': ai.get('isTaxInvoice'),
        'aiNotes': ai.get('notes', ''),
        'aiStatus': r['ai_status'], 'aiError': r['ai_error'],
        'officeNote': r['office_note'], 'addedBy': r['added_by'],
        'docType': r['doc_type'] or (ai.get('docType') if ai.get('docType') in DOC_TYPES else None),
        'category': r['category'] or (ai.get('category') if ai.get('category') in CATEGORIES else None),
        'mismatch': r['kind'] == 'invoice' and inv_total is not None and abs(inv_total - float(r['amount'])) > 0.01,
        'duplicate': bool(key and key in dup_keys),
        'updatedAt': _iso_ts(r['updated_at']),
    }


def _dup_key(r):
    if not r['invoice_no'] or not r['supplier']:
        return None
    return (re.sub(r'\W', '', r['supplier'].lower())[:12], re.sub(r'\W', '', r['invoice_no'].lower()))


def _shrink(data):
    """-> (jpeg, thumb_jpeg). Upright (phone EXIF), at most PHOTO_EDGE px."""
    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
    except Exception:
        raise CashError('A photo could not be read. Take it again with the camera (JPG or PNG).')
    if img.mode not in ('RGB', 'L'):
        bg = Image.new('RGB', img.size, 'white')
        bg.paste(img, mask=img.convert('RGBA').split()[-1])
        img = bg
    big = img.copy()
    big.thumbnail((PHOTO_EDGE, PHOTO_EDGE))
    out = io.BytesIO()
    big.save(out, format='JPEG', quality=85)
    small = img.copy()
    small.thumbnail((THUMB_EDGE, THUMB_EDGE))
    tout = io.BytesIO()
    small.save(tout, format='JPEG', quality=75)
    return out.getvalue(), tout.getvalue()


def _check_source(employee_id, source_id):
    if source_id in (None, '', 'none'):
        return None
    try:
        sid = int(source_id)
    except (TypeError, ValueError):
        raise CashError('Bad money source')
    if not db.q_one("SELECT 1 FROM cash_sources WHERE id = %s AND employee_id = %s", (sid, str(employee_id))):
        raise CashError('That money is no longer on the list. Choose again.')
    return sid


def _check_photos(photos):
    if len(photos) > MAX_PHOTOS:
        raise CashError(f'At most {MAX_PHOTOS} photos for one invoice')
    for _, data in photos:
        if not data:
            raise CashError('A photo is empty. Take it again.')
        if len(data) > MAX_PHOTO_BYTES:
            raise CashError('A photo is too large')


def _insert_photos(cur, invoice_id, shrunk):
    for seq, (big, thumb) in enumerate(shrunk):
        cur.execute("""INSERT INTO cash_invoice_photos (invoice_id, seq, mime, data, thumb)
                       VALUES (%s, %s, 'image/jpeg', %s, %s)""", (invoice_id, seq, Binary(big), Binary(thumb)))


def create_invoice(employee_id, added_by, fields, photos):
    """Save one invoice + its photos. photos: [(filename, bytes)]. fields:
    total (required), sourceId (optional), site, note. Starts the AI read.
    paidBy='supplier': an invoice the supplier handed him, nothing paid: no total, no money source."""
    from_supplier = fields.get('paidBy') == 'supplier'
    if added_by == 'employee' and not photos:
        raise CashError('Take a photo of the invoice')
    _check_photos(photos)
    total = 0 if from_supplier else _money(fields.get('total'))
    sid = None if from_supplier else _check_source(employee_id, fields.get('sourceId'))
    shrunk = [_shrink(data) for _, data in photos]

    def write(conn):
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO cash_invoices
                           (kind, employee_id, source_id, site, note, typed_total, amount, added_by, ai_status,
                            supplier, invoice_no)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                        ('supplier' if from_supplier else 'invoice', str(employee_id), sid, _text(fields.get('site'), 120), _text(fields.get('note'), 500),
                         total, total, added_by, 'pending' if shrunk else 'skipped',
                         _text(fields.get('supplier'), 200), _text(fields.get('invoiceNo'), 80)))
            iid = cur.fetchone()[0]
            _insert_photos(cur, iid, shrunk)
            return iid
    iid = db.transaction(write)
    if shrunk:
        start_ai_read(iid)
    return iid


def create_petty(employee_id, added_by, fields, photos):
    """Cash he handed someone at site. No invoice: who got it and what for are required,
    a photo (a signed paper) is optional. Counts against his money at once; never AI-read."""
    amount = _money(fields.get('amount'))
    paid_to = _text(fields.get('paidTo'), 120)
    if not paid_to:
        raise CashError('Write who you gave it to')
    purpose = _text(fields.get('purpose'), 300)
    if not purpose:
        raise CashError('Write what it was for')
    _check_photos(photos)
    sid = _check_source(employee_id, fields.get('sourceId'))
    when = _iso_date(fields.get('date')) or date.today()
    shrunk = [_shrink(data) for _, data in photos]

    def write(conn):
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO cash_invoices
                           (employee_id, source_id, kind, paid_to, purpose, note, typed_total, amount,
                            invoice_date, added_by, ai_status)
                           VALUES (%s, %s, 'petty', %s, %s, %s, %s, %s, %s, %s, 'skipped') RETURNING id""",
                        (str(employee_id), sid, paid_to, purpose, _text(fields.get('note'), 500),
                         amount, amount, when, added_by))
            iid = cur.fetchone()[0]
            _insert_photos(cur, iid, shrunk)
            return iid
    return db.transaction(write)


def add_cash(employee_id, added_by, fields):
    amount = _money(fields.get('amount'))
    given_by = _text(fields.get('givenBy'), 80) or 'Manager'
    when = _iso_date(fields.get('date')) or date.today()
    row = db.q_one("""INSERT INTO cash_sources (employee_id, kind, amount, source_date, given_by, note, added_by)
                      VALUES (%s, 'cash', %s, %s, %s, %s, %s) RETURNING id""",
                   (str(employee_id), amount, when, given_by, _text(fields.get('note'), 300), added_by))
    return row['id']


def buyer_delete_invoice(buyer, invoice_id):
    """He may take back his own invoice until the office has ticked it Checked."""
    n = db.execute("""DELETE FROM cash_invoices WHERE id = %s AND employee_id = %s
                      AND added_by = 'employee' AND NOT checked""", (int(invoice_id), str(buyer['id'])))
    if not n:
        raise CashError('This invoice can no longer be removed from the phone. Ask the office.')


def buyer_delete_cash(buyer, source_id):
    """He may take back cash he recorded, while no invoice uses it."""
    n = db.execute("""DELETE FROM cash_sources s WHERE s.id = %s AND s.employee_id = %s
                      AND s.kind = 'cash' AND s.added_by = 'employee'
                      AND NOT EXISTS (SELECT 1 FROM cash_invoices i WHERE i.source_id = s.id)""",
                   (int(source_id), str(buyer['id'])))
    if not n:
        raise CashError('This cash already has invoices on it. Ask the office.')


def buyer_view(buyer):
    """The phone page: his money with what's left, his recent invoices. No office fields."""
    import labour_log_service as labour_log
    sources = _sources(buyer['id'])
    rows = _invoice_rows(buyer['id'], limit=60)
    photos = _photo_ids([r['id'] for r in rows])
    return {
        'name': buyer['name'],
        'sites': labour_log.list_sites(),
        'totals': _totals(buyer['id'], sources),
        'sources': [{k: s[k] for k in ('id', 'kind', 'label', 'date', 'givenBy', 'amount', 'covered',
                                        'left', 'invoiceCount', 'addedBy')} for s in sources],
        'invoices': [_invoice_public(r, photos.get(r['id'], [])) for r in rows],
    }


def staff_view(person):
    """The staff page: what the company owes him for invoices he paid, and what he sent."""
    import labour_log_service as labour_log
    sources = _sources(person['id'])
    totals = _totals(person['id'], sources)
    rows = _invoice_rows(person['id'], limit=60)
    photos = _photo_ids([r['id'] for r in rows])
    return {
        'sites': labour_log.list_sites(),
        'owed': _num(-totals['withHim']),
        'invoices': [_invoice_public(r, photos.get(r['id'], [])) for r in rows if r['kind'] != 'petty'],
        'repayments': [{'id': s['id'], 'date': s['date'], 'amount': s['amount']} for s in reversed(sources)],
    }


# ---------------------------------------------------------------------------
# Office
# ---------------------------------------------------------------------------

def buyers():
    """People with the link on, a staff page, or any cash record."""
    rows = db.q("""SELECT e.id, e.name, e.designation, e.cash_purchase_enabled, e.checkin_token,
                          (SELECT COUNT(*) FROM cash_invoices i WHERE i.employee_id = e.id AND NOT i.checked) AS unchecked
                   FROM employees e
                   WHERE e.cash_purchase_enabled
                      OR EXISTS (SELECT 1 FROM app_users u WHERE u.employee_id = e.id AND u.active)
                      OR EXISTS (SELECT 1 FROM cash_sources s WHERE s.employee_id = e.id)
                      OR EXISTS (SELECT 1 FROM cash_invoices i WHERE i.employee_id = e.id)
                   ORDER BY e.name""")
    return [{'id': r['id'], 'name': r['name'], 'designation': r['designation'],
             'enabled': r['cash_purchase_enabled'], 'token': r['checkin_token'] if r['cash_purchase_enabled'] else '',
             'unchecked': r['unchecked']} for r in rows]


def overview(employee_id):
    emp = db.q_one("SELECT id, name, cash_purchase_enabled FROM employees WHERE id = %s", (str(employee_id),))
    if emp is None:
        return None
    sources = _sources(employee_id)
    rows = _invoice_rows(employee_id)
    photos = _photo_ids([r['id'] for r in rows])
    seen, dups = set(), set()
    for r in rows:
        k = _dup_key(r)
        if k:
            (dups if k in seen else seen).add(k)
    return {
        'employee': {'id': emp['id'], 'name': emp['name']},
        # 'float': he spends money the company gave him. 'repay': he pays himself and is paid back.
        'mode': 'float' if emp['cash_purchase_enabled'] or any(s['kind'] == 'cheque' for s in sources) else 'repay',
        'totals': _totals(employee_id, sources),
        'sources': sources,
        'invoices': [_invoice_office(r, photos.get(r['id'], []), dups) for r in rows],
    }


_INVOICE_FIELDS = {
    'site': ('site', lambda v: _text(v, 120)),
    'note': ('note', lambda v: _text(v, 500)),
    'officeNote': ('office_note', lambda v: _text(v, 1000)),
    'supplier': ('supplier', lambda v: _text(v, 200)),
    'supplierTrn': ('supplier_trn', lambda v: _text(v, 40)),
    'invoiceNo': ('invoice_no', lambda v: _text(v, 80)),
    'invoiceDate': ('invoice_date', lambda v: _iso_date(v)),
    'amount': ('amount', lambda v: _money(v)),
    'invExVat': ('inv_ex_vat', lambda v: _money(v, allow_zero=True, allow_none=True)),
    'invVat': ('inv_vat', lambda v: _money(v, allow_zero=True, allow_none=True)),
    'invTotal': ('inv_total', lambda v: _money(v, allow_zero=True, allow_none=True)),
    'checked': ('checked', bool),
    'paidTo': ('paid_to', lambda v: _text(v, 120)),
    'purpose': ('purpose', lambda v: _text(v, 300)),
    'docType': ('doc_type', lambda v: _choice(v, DOC_TYPES, 'Bad type')),
    'category': ('category', lambda v: _choice(v, CATEGORIES, 'Bad category')),
}


def _choice(v, allowed, error):
    """One of allowed, or '' / None to clear it."""
    if v in (None, ''):
        return None
    if v not in allowed:
        raise CashError(error)
    return v


def update_invoice(invoice_id, changes):
    row = db.q_one("SELECT id, employee_id, kind, typed_total, inv_total FROM cash_invoices WHERE id = %s",
                   (int(invoice_id),))
    if row is None:
        return None
    if 'kind' in changes:
        return _set_who_paid(row, changes['kind'])
    if row['kind'] == 'supplier':       # nothing was paid: no amount and no money source to set
        changes = {k: v for k, v in changes.items() if k not in ('amount', 'sourceId')}
    sets, params = [], []
    for key, value in changes.items():
        if key == 'sourceId':
            sets.append('source_id = %s')
            params.append(_check_source(row['employee_id'], value))
        elif key in _INVOICE_FIELDS:
            col, conv = _INVOICE_FIELDS[key]
            sets.append(f'{col} = %s')
            params.append(conv(value))
    if not sets:
        raise CashError('Nothing to change')
    db.execute(f"UPDATE cash_invoices SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
               params + [int(invoice_id)])
    return True


def _set_who_paid(row, kind):
    """The office corrects 'I paid' / 'from the supplier'."""
    if row['kind'] == 'petty' or kind not in ('invoice', 'supplier'):
        raise CashError('Petty cash has no invoice' if row['kind'] == 'petty' else 'Choose who paid')
    if kind == 'supplier':
        db.execute("UPDATE cash_invoices SET kind = 'supplier', amount = 0, source_id = NULL, updated_at = now() "
                   "WHERE id = %s", (row['id'],))
        return True
    amount = float(row['typed_total'] or 0) or float(row['inv_total'] or 0)
    if amount <= 0:
        raise CashError('Type the total on the invoice and save it first')
    db.execute("UPDATE cash_invoices SET kind = 'invoice', amount = %s, updated_at = now() WHERE id = %s",
               (amount, row['id']))
    return True


def delete_invoice(invoice_id):
    return db.execute("DELETE FROM cash_invoices WHERE id = %s", (int(invoice_id),)) > 0


def add_photos(invoice_id, photos):
    """Office adds pages to an invoice (e.g. a paper invoice typed in by hand)."""
    row = db.q_one("SELECT id FROM cash_invoices WHERE id = %s", (int(invoice_id),))
    if row is None:
        return None
    shrunk = [_shrink(data) for _, data in photos]
    if not shrunk:
        raise CashError('Choose a photo')

    def write(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM cash_invoice_photos WHERE invoice_id = %s",
                        (int(invoice_id),))
            start = cur.fetchone()[0]
            for i, (big, thumb) in enumerate(shrunk):
                cur.execute("""INSERT INTO cash_invoice_photos (invoice_id, seq, mime, data, thumb)
                               VALUES (%s, %s, 'image/jpeg', %s, %s)""",
                            (int(invoice_id), start + i, Binary(big), Binary(thumb)))
            cur.execute("UPDATE cash_invoices SET ai_status = 'pending', ai_error = '' WHERE id = %s",
                        (int(invoice_id),))
    db.transaction(write)
    start_ai_read(int(invoice_id))
    return True


def get_photo(photo_id, thumb=False):
    col = 'COALESCE(thumb, data)' if thumb else 'data'
    row = db.q_one(f"SELECT {col} AS data, mime, invoice_id FROM cash_invoice_photos WHERE id = %s",
                   (int(photo_id),))
    if row is None:
        return None
    return bytes(row['data']), row['mime']


def bpv_cheque(bpv_no, cheque_no):
    """Sum and details of one cheque on one BPV (several lines can share it)."""
    rows = db.q("""SELECT company, description, cheque_date, debit FROM bpv_line_items
                   WHERE bpv_no = %s AND cheque_no = %s ORDER BY id""", (str(bpv_no), str(cheque_no)))
    if not rows:
        return None
    return {'amount': _num(sum(float(r['debit'] or 0) for r in rows)),
            'company': rows[0]['company'], 'description': ' | '.join(_text(r['description'], 200) for r in rows),
            'chequeDate': rows[0]['cheque_date']}


def bpv_candidates(employee_id, search=None):
    """BPV cheques the office may tick as this person's float. Without a search:
    lines naming him that aren't salary. With a search: any cheque by its
    cheque number or BPV number (e.g. the ones paid through Mohammed Hesham)."""
    emp = db.q_one("SELECT id, name FROM employees WHERE id = %s", (str(employee_id),))
    if emp is None:
        return None
    if search and _text(search, 40):
        s = _text(search, 40)
        where, params = "(l.cheque_no = %s OR l.bpv_no = %s)", [s, s]
    else:
        words = [w for w in re.split(r'\s+', (emp['name'] or '').lower()) if len(w) >= 4]
        term = words[-1] if words else (emp['name'] or '').lower()
        if not term:
            return []
        like = f'%{term}%'
        where = """(l.company ILIKE %s OR l.description ILIKE %s)
                   AND l.description NOT ILIKE '%%salary%%' AND l.cheque_no <> ''"""
        params = [like, like]
    rows = db.q(f"""SELECT l.bpv_no, l.cheque_no, MAX(l.id) AS last_id, SUM(l.debit) AS amount,
                           MIN(l.cheque_date) AS cheque_date, MIN(l.date) AS bpv_date,
                           STRING_AGG(DISTINCT l.company, ' / ') AS company,
                           STRING_AGG(l.description, ' | ') AS description
                    FROM bpv_line_items l
                    WHERE {where}
                    GROUP BY l.bpv_no, l.cheque_no
                    ORDER BY MAX(l.id) DESC LIMIT 80""", params)
    linked = {(r['bpv_no'], r['cheque_no']) for r in db.q(
        "SELECT bpv_no, cheque_no FROM cash_sources WHERE employee_id = %s AND kind = 'cheque'", (str(employee_id),))}
    return [{'bpvNo': r['bpv_no'], 'chequeNo': r['cheque_no'], 'amount': _num(r['amount'] or 0),
             'chequeDate': r['cheque_date'], 'bpvDate': r['bpv_date'], 'company': r['company'] or '',
             'description': _text(r['description'], 400),
             'linked': (r['bpv_no'], r['cheque_no']) in linked} for r in rows]


def add_cheque_source(employee_id, bpv_no, cheque_no, amount=None, note=''):
    if not db.q_one("SELECT 1 FROM employees WHERE id = %s", (str(employee_id),)):
        raise CashError('Employee not found')
    chq = bpv_cheque(bpv_no, cheque_no)
    if chq is None:
        raise CashError(f'No cheque {cheque_no} on BPV {bpv_no}')
    amt = _money(amount) if amount not in (None, '') else _money(chq['amount'])
    row = db.q_one("""INSERT INTO cash_sources (employee_id, kind, bpv_no, cheque_no, amount, source_date, note, added_by)
                      VALUES (%s, 'cheque', %s, %s, %s, %s, %s, 'office')
                      ON CONFLICT (employee_id, bpv_no, cheque_no) WHERE kind = 'cheque' DO NOTHING
                      RETURNING id""",
                   (str(employee_id), str(bpv_no), str(cheque_no), amt, bpv_date(chq['chequeDate']),
                    _text(note, 300)))
    if row is None:
        raise CashError('This cheque is already on the list')
    return row['id']


def update_source(source_id, changes):
    sets, params = [], []
    if 'amount' in changes:
        sets.append('amount = %s')
        params.append(_money(changes['amount']))
    if 'date' in changes:
        sets.append('source_date = %s')
        params.append(_iso_date(changes['date']))
    if 'givenBy' in changes:
        sets.append('given_by = %s')
        params.append(_text(changes['givenBy'], 80))
    if 'note' in changes:
        sets.append('note = %s')
        params.append(_text(changes['note'], 300))
    if not sets:
        raise CashError('Nothing to change')
    return db.execute(f"UPDATE cash_sources SET {', '.join(sets)} WHERE id = %s",
                      params + [int(source_id)]) > 0


def delete_source(source_id):
    """Its invoices stay, with no source (they still count against his total)."""
    return db.execute("DELETE FROM cash_sources WHERE id = %s", (int(source_id),)) > 0


def unchecked_count():
    return db.q_one("SELECT COUNT(*) AS n FROM cash_invoices WHERE NOT checked")['n']


# ---------------------------------------------------------------------------
# Downloads: Excel list + ZIP of the photos, for the VAT pack
# ---------------------------------------------------------------------------

def _export_rows(employee_id, date_from, date_to):
    rows = db.q("""SELECT i.*, s.kind AS s_kind, s.cheque_no AS s_cheque_no, s.bpv_no AS s_bpv_no,
                          s.given_by AS s_given_by,
                          COALESCE(i.invoice_date, (i.created_at AT TIME ZONE 'Asia/Dubai')::date) AS day
                   FROM cash_invoices i LEFT JOIN cash_sources s ON s.id = i.source_id
                   WHERE i.employee_id = %s
                     AND COALESCE(i.invoice_date, (i.created_at AT TIME ZONE 'Asia/Dubai')::date)
                         BETWEEN %s AND %s
                   ORDER BY day, i.id""",
                (str(employee_id), _iso_date(date_from, required=True), _iso_date(date_to, required=True)))
    if not rows:
        a, b = _iso_date(date_from, required=True), _iso_date(date_to, required=True)
        raise CashError(f"No invoices dated between {a:%d/%m/%Y} and {b:%d/%m/%Y}. "
                        "Move the From date back to include them.")
    return rows


SHEETS = (('tax', 'Tax invoices', '1 Tax invoices'),
          ('other', 'Other receipts', '2 Other receipts'),
          ('petty', 'Petty cash given', '3 Petty cash'))
_DOC_LABEL = {'tax_invoice': 'Tax invoice', 'invoice': 'Invoice', 'receipt': 'Receipt'}


def _sheet_of(r):
    """Which part of the VAT download a row belongs to: 'tax' (the VAT claim list), 'other', 'petty'.
    Rows the AI has not typed (read before 2026-12-18, or not read) count as a tax invoice when they
    show a supplier TRN and VAT."""
    if r['kind'] == 'petty':
        return 'petty'
    if r.get('doc_type'):
        return 'tax' if r['doc_type'] == 'tax_invoice' else 'other'
    return 'tax' if (r.get('supplier_trn') or '').strip() and float(r.get('inv_vat') or 0) > 0 else 'other'


def export_xlsx(employee_id, date_from, date_to):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    emp = db.q_one("SELECT name FROM employees WHERE id = %s", (str(employee_id),))
    rows = _export_rows(employee_id, date_from, date_to)
    photos = _photo_ids([r['id'] for r in rows])
    who = emp['name'] if emp else employee_id
    wb = Workbook()
    wb.remove(wb.active)
    bold = Font(bold=True)

    for key, title, _ in SHEETS:
        ws = wb.create_sheet(title)
        ws.append([f"{title} - {who} - {date_from} to {date_to}"])
        ws['A1'].font = Font(bold=True, size=12)
        part = [r for r in rows if _sheet_of(r) == key]
        if key == 'petty':
            ws.append(['No.', 'Date', 'Given to', 'What for', 'Amount', 'Paid from', 'Checked', 'Office note',
                       'Photos'])
            for n, r in enumerate(part, 1):
                ws.append([n, r['day'], r['paid_to'], r['purpose'], _num(r['amount']), _source_label_of(r),
                           'Yes' if r['checked'] else '', r['office_note'], len(photos.get(r['id'], []))])
                ws.cell(row=ws.max_row, column=2).number_format = 'dd/mm/yyyy'
            sums, widths = ('E',), (5, 11, 24, 30, 12, 24, 8, 30, 7)
        else:
            ws.append(['No.', 'Date', 'Supplier', 'Supplier TRN', 'Invoice no.', 'Type', 'Category', 'Billed to',
                       'Ex-VAT', 'VAT', 'Invoice total', 'Amount counted', 'Paid from', 'Site', 'Checked',
                       'Office note', 'Photos'])
            for n, r in enumerate(part, 1):
                ai = r['ai_data'] or {}
                doc = r['doc_type'] or ai.get('docType')
                cat = r['category'] or ai.get('category')
                ws.append([n, r['day'], r['supplier'], r['supplier_trn'], r['invoice_no'],
                           _DOC_LABEL.get(doc, ''), (cat or '').capitalize(), ai.get('billedTo', ''),
                           _num(r['inv_ex_vat']), _num(r['inv_vat']), _num(r['inv_total']), _num(r['amount']),
                           'From the supplier, not paid by him' if r['kind'] == 'supplier' else _source_label_of(r),
                           r['site'], 'Yes' if r['checked'] else '', r['office_note'],
                           len(photos.get(r['id'], []))])
                ws.cell(row=ws.max_row, column=2).number_format = 'dd/mm/yyyy'
            sums, widths = ('I', 'J', 'K', 'L'), (5, 11, 30, 17, 14, 12, 11, 24, 11, 10, 12, 13, 24, 16, 8, 30, 7)
        for c in ws[2]:
            c.font = bold
        last = ws.max_row
        total_row = [''] * len(widths)
        total_row[2] = 'TOTAL'
        for col in sums:
            idx = ord(col) - ord('A')
            total_row[idx] = f'=SUM({col}3:{col}{last})' if last >= 3 else 0
        ws.append(total_row)
        for c in ws[ws.max_row]:
            c.font = bold
        for i, width in enumerate(widths):
            ws.column_dimensions[chr(ord('A') + i)].width = width
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_zip(employee_id, date_from, date_to):
    """The photos in three folders, named so they sort with the Excel sheets:
    1 Tax invoices/001_2026-12-17_Supplier_p1.jpg, ... 3 Petty cash/001_2026-12-18_Mohammed_p1.jpg"""
    rows = _export_rows(employee_id, date_from, date_to)
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_STORED) as z:
        for key, _, folder in SHEETS:
            for n, r in enumerate([r for r in rows if _sheet_of(r) == key], 1):
                label = r['paid_to'] if key == 'petty' else r['supplier']
                name = re.sub(r'[^A-Za-z0-9]+', '_', label or 'invoice').strip('_')[:40] or 'invoice'
                pages = db.q("SELECT data FROM cash_invoice_photos WHERE invoice_id = %s ORDER BY seq, id", (r['id'],))
                for page, p in enumerate(pages, 1):
                    z.writestr(f"{folder}/{n:03d}_{r['day']}_{name}_p{page}.jpg", bytes(p['data']))
    return out.getvalue(), len(rows)


# ---------------------------------------------------------------------------
# AI read (background, non-fatal)
# ---------------------------------------------------------------------------

_SCHEMA = {
    "type": "object",
    "properties": {
        "supplierName": {"type": "string"},
        "supplierTrn": {"type": "string"},
        "invoiceNo": {"type": "string"},
        "invoiceDate": {"type": "string"},
        "billedTo": {"type": "string"},
        "isTaxInvoice": {"type": "boolean"},
        "docType": {"type": "string", "enum": list(DOC_TYPES)},
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "subtotalExVat": {"type": "number"},
        "vat": {"type": "number"},
        "total": {"type": "number"},
        "amountsReadable": {"type": "boolean"},
        "notes": {"type": "string"},
    },
    "required": ["supplierName", "supplierTrn", "invoiceNo", "invoiceDate", "billedTo", "isTaxInvoice",
                 "docType", "category",
                 "subtotalExVat", "vat", "total", "amountsReadable", "notes"],
    "additionalProperties": False,
}

_PROMPT = """These photos are ONE supplier invoice (or cash memo / receipt) from a shop in the UAE. \
Our company, Newell Electromechanical Works L.L.C, bought building materials there in cash. \
If there are several photos they are pages of the same invoice.

Transcribe exactly as printed; these figures go into our VAT records.
- supplierName: the shop / company that issued the invoice (letterhead), not the customer.
- supplierTrn: the supplier's 15-digit TRN as printed, digits only; "" if none.
- invoiceNo: the invoice / bill / memo number exactly as printed; "" if none.
- invoiceDate: YYYY-MM-DD. UAE invoices write dates day-first (05/11/2026 = 2026-11-05). "" if none.
- billedTo: the customer name written on the invoice ("" if blank or just "Cash").
- isTaxInvoice: true only if the document says "Tax Invoice" and shows VAT.
- docType: "tax_invoice" only if it says Tax Invoice and shows the supplier's TRN and VAT; "receipt" for \
till slips, fuel and food receipts and cash memos; "invoice" for any other invoice or bill.
- category: what was bought. "materials" (building, electrical, plumbing, paint and other site materials), \
"fuel", "food" (meals, drinks, water), "tools" (tools and equipment), "transport" (taxi, delivery, \
parking, tolls), "other".
- subtotalExVat, vat, total: the invoice's own final figures in AED, after any discount. \
If no VAT is shown, vat = 0 and subtotalExVat = total. If the supplier takes a discount or round-off \
AFTER VAT, total is the final amount payable and vat is what is printed.
- amountsReadable: false if the total cannot be read with confidence (blurred, cut off, handwritten over).
- notes: anything a bookkeeper should know (handwritten changes, two totals, missing pages, not an invoice \
but a quotation or delivery note); "" if nothing.
Plain numbers only, no thousands separators."""


def start_ai_read(invoice_id):
    threading.Thread(target=_ai_read_safe, args=(int(invoice_id),), daemon=True,
                     name=f"cash-invoice-{invoice_id}").start()


def _ai_read_safe(invoice_id):
    import anthropic
    try:
        _ai_read(invoice_id)
    except Exception as e:  # never let a background read take anything down
        # Plain words for the office page; the full error goes to the server log.
        print(f"cash invoice {invoice_id}: AI read failed: {e}")
        if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            msg = 'The AI key on this server is not valid. Type the figures in, or press Read again on the live app.'
        elif isinstance(e, (anthropic.APIStatusError, anthropic.APIConnectionError)):
            msg = 'The AI service was busy. Press Read again in a few minutes, or type the figures in.'
        elif isinstance(e, RuntimeError):
            msg = f'{e}. Type the figures in.'
        else:
            msg = 'The photo could not be read. Type the figures in.'
        try:
            db.execute("UPDATE cash_invoices SET ai_status = 'failed', ai_error = %s WHERE id = %s",
                       (msg, invoice_id))
        except Exception:
            pass


def _ai_read(invoice_id):
    import base64
    import anthropic

    api_key = os.getenv('ANTHROPIC_API_KEY', '')
    if not api_key:
        db.execute("UPDATE cash_invoices SET ai_status = 'skipped', ai_error = 'No AI key on this server' "
                   "WHERE id = %s", (invoice_id,))
        return
    photos = db.q("SELECT data FROM cash_invoice_photos WHERE invoice_id = %s ORDER BY seq, id", (invoice_id,))
    if not photos:
        db.execute("UPDATE cash_invoices SET ai_status = 'skipped', ai_error = 'No photo' WHERE id = %s",
                   (invoice_id,))
        return
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.standard_b64encode(bytes(p['data'])).decode('ascii')}}
               for p in photos]
    content.append({"type": "text", "text": _PROMPT})

    client = anthropic.Anthropic(api_key=api_key, max_retries=3)
    message, last_err = None, None
    for model in AI_MODELS:
        try:
            message = client.messages.create(
                model=model, max_tokens=4000,
                messages=[{"role": "user", "content": content}],
                extra_body={"output_config": {"format": {"type": "json_schema", "schema": _SCHEMA}}},
            )
            break
        except anthropic.APIStatusError as e:
            last_err = e
            if getattr(e, 'status_code', None) not in (429, 500, 502, 503, 504, 529):
                raise
        except anthropic.APIConnectionError as e:
            last_err = e
    if message is None:
        raise last_err
    if message.stop_reason == 'refusal':
        raise RuntimeError('The photo could not be read')
    text = next((b.text for b in message.content if b.type == 'text'), None)
    if not text:
        raise RuntimeError('Nothing could be read from the photo')
    data = json.loads(text)

    readable = bool(data.get('amountsReadable'))
    inv_date = None
    try:
        inv_date = datetime.strptime(str(data.get('invoiceDate') or '')[:10], '%Y-%m-%d').date()
    except ValueError:
        pass

    def money(key):
        try:
            v = round(float(data.get(key)), 2)
        except (TypeError, ValueError):
            return None
        return v if readable and v >= 0 else None

    # Only fill what is still empty: an office edit is never overwritten by a re-read.
    db.execute("""UPDATE cash_invoices SET
                    supplier     = CASE WHEN supplier = '' THEN %s ELSE supplier END,
                    supplier_trn = CASE WHEN supplier_trn = '' THEN %s ELSE supplier_trn END,
                    invoice_no   = CASE WHEN invoice_no = '' THEN %s ELSE invoice_no END,
                    invoice_date = COALESCE(invoice_date, %s),
                    inv_ex_vat   = COALESCE(inv_ex_vat, %s),
                    inv_vat      = COALESCE(inv_vat, %s),
                    inv_total    = COALESCE(inv_total, %s),
                    doc_type     = COALESCE(doc_type, %s),
                    category     = COALESCE(category, %s),
                    ai_data = %s, ai_status = 'done', ai_error = ''
                  WHERE id = %s""",
               (_text(data.get('supplierName'), 200), re.sub(r'\D', '', str(data.get('supplierTrn') or ''))[:20],
                _text(data.get('invoiceNo'), 80), inv_date, money('subtotalExVat'), money('vat'), money('total'),
                data.get('docType') if data.get('docType') in DOC_TYPES else None,
                data.get('category') if data.get('category') in CATEGORIES else None,
                json.dumps(data), invoice_id))


def reread(invoice_id):
    row = db.q_one("SELECT kind FROM cash_invoices WHERE id = %s", (int(invoice_id),))
    if row is None:
        return None
    if row['kind'] == 'petty':
        raise CashError('Petty cash has no invoice to read')
    db.execute("UPDATE cash_invoices SET ai_status = 'pending', ai_error = '' WHERE id = %s", (int(invoice_id),))
    start_ai_read(int(invoice_id))
    return True
