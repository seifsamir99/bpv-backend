"""
Delivery Orders: suppliers' signed delivery notes, filed with their scan and
compared with the LPO they deliver.

Two ways in:
  - office:   uploads a scan (one PDF often holds many delivery notes). Each page
              is saved as its own row at once, then Claude reads the whole upload
              in a background thread, says which pages belong together, and those
              rows are merged. A failed read therefore never loses a scan.
  - engineer: photographs ONE delivery note on bpv-checkin /do/<token>.

Rules (the user, 2026-12-21; see directives/delivery_orders.md):
  - Only CHECKED delivery orders count as delivered: handwriting gets misread.
  - Ordered / delivered / to come are derived on read, never stored.
  - A line counts against the LPO line whose item_key it carries (lpo_item_key).
    It is set automatically only when the description is identical or the item
    code is in the LPO line; anything else is a suggestion the office picks.
    Equal LPO lines are added together (LPO 1826 lists one Y branch twice).
  - The AI only fills empty fields, and never touches a checked one.

Access for engineers: their own checkin_token, gated on
employees.delivery_order_enabled. The public payload has no office notes and
nothing about LPO lines or prices.

Tables: delivery_orders, delivery_order_lines, delivery_order_pages,
delivery_lpo_closed (execution/migrate_delivery_orders.py).
"""
import base64
import json
import os
import re
import threading
import uuid
from datetime import date

from psycopg2 import Binary
from psycopg2.extras import RealDictCursor, execute_values

import db
import labour_log_service as labour_log
from cash_purchase_service import AI_MODELS, CashError, MAX_PHOTO_BYTES, PHOTO_EDGE, _shrink, _text
from materials_service import _UNITS, item_key, tidy_unit

MAX_PAGES = 40            # one office upload
MAX_PHOTOS = 6            # one delivery note from a phone
MAX_LINES = 300
MAX_PDF_BYTES = 40 * 1024 * 1024
MAX_READ_BYTES = 22 * 1024 * 1024   # images of one upload; the API request limit is 32 MB as base64
STALE_READ_MINUTES = 15   # a read lost to a server restart is reported as failed after this
OUR_TRN = '100280024900003'


class DeliveryError(CashError):
    """A refusal the user should see verbatim."""


class NeedsConfirm(DeliveryError):
    """Unusual but possible; the page asks and re-sends with confirmDuplicate."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _date(v, strict=True):
    s = str(v or '').strip()[:10]
    if not s:
        return None
    try:
        d = date.fromisoformat(s)
        if 2000 <= d.year <= 2100:
            return d
    except ValueError:
        pass
    if strict:
        raise DeliveryError('Bad date')
    return None


def _qty(v):
    """A quantity as typed: a number or "1,100". None when it is not a number."""
    try:
        n = float(str(v if v is not None else '').replace(',', '').strip())
    except ValueError:
        return None
    return n if n == n and abs(n) < 1e9 else None


def _num(v):
    f = round(float(v or 0), 3)
    return int(f) if f == int(f) else f


def _iso(d):
    return d.isoformat() if d else ''


def _alnum(s):
    return re.sub(r'[^A-Z0-9]', '', str(s or '').upper())


def _norm_no(do_no):
    """"DO-2026/4610" -> "DO20264610"; leading zeros of a plain number don't matter."""
    return _alnum(do_no).lstrip('0')


def _same_supplier(a, b):
    if a['supplier_trn'] and b['supplier_trn']:
        return a['supplier_trn'] == b['supplier_trn']
    x, y = sorted((_alnum(a['supplier']), _alnum(b['supplier'])), key=len)
    return bool(x) and (y.startswith(x) or (len(x) >= 8 and x[:8] == y[:8]))


def _is_duplicate(a, b):
    """The same paper filed twice (engineer and office both sent it)."""
    if a['id'] == b['id']:
        return False
    short, long_ = sorted((_norm_no(a['do_no']), _norm_no(b['do_no'])), key=len)
    if not short:
        return False
    same_no = short == long_ or (len(short) >= 4 and short.isdigit() and long_.endswith(short))
    return same_no and _same_supplier(a, b)


# ---------------------------------------------------------------------------
# LPOs and matching
# ---------------------------------------------------------------------------

def _lpo_rows(number=None):
    sql = """SELECT lpo_number, supplier_name, project, to_char(lpo_date, 'YYYY-MM-DD') AS lpo_date, line_items
             FROM lpo_records"""
    if number:
        return db.q(sql + " WHERE lpo_number = %s", (number,))
    return db.q(sql + " ORDER BY lpo_date DESC NULLS LAST, id DESC")


def _tail_no(text):
    m = re.search(r'(\d{3,})\D*$', text)
    return m.group(1) if m else ''


def resolve_lpo(printed, numbers=None):
    """What is printed on the paper -> our LPO number. "1803" finds LPO-2026-1803.
    Unknown or ambiguous numbers are kept as printed."""
    text = _text(printed, 60)
    if not text:
        return ''
    if numbers is None:
        numbers = [r['lpo_number'] for r in _lpo_rows()]
    exact = [n for n in numbers if _alnum(n) == _alnum(text)]
    if exact:
        return exact[0]
    tail = _tail_no(text)
    hits = [n for n in numbers if tail and _tail_no(n) == tail]
    return hits[0] if len(hits) == 1 else text


def lpo_lines(line_items):
    """An LPO's lines added up per item: [{key, description, unit, ordered}].
    ordered is None when the LPO has a text quantity such as "Per Sqft"."""
    out = {}
    for it in (line_items or []):
        key = item_key(it.get('description'))
        if not key:
            continue
        qty = _qty(it.get('quantity'))
        row = out.get(key)
        if row is None:
            out[key] = {'key': key, 'description': _text(it.get('description'), 400),
                        'unit': tidy_unit(it.get('unit')), 'ordered': qty}
        elif qty is not None:
            row['ordered'] = (row['ordered'] or 0) + qty
    return list(out.values())


# Nos / Pcs / Each are the same count. Anything that is not a known unit
# ("1.2KW" typed in the unit box of LPO 1803) says nothing, so it never warns.
_KNOWN_UNITS = set(_UNITS.values()) | {'Gallon'}


def _unit(u):
    s = tidy_unit(u)
    if _alnum(s) in ('GALLO', 'GALLON', 'GALLONS', 'GLN', 'GAL'):
        s = 'Gallon'
    return 'Nos' if s in ('Nos', 'Pcs', 'Each') else s


def units_differ(a, b):
    x, y = _unit(a), _unit(b)
    return x in _KNOWN_UNITS and y in _KNOWN_UNITS and x != y


def auto_key(line, options):
    """The LPO line this item certainly is, or None."""
    key = item_key(line.get('description'))
    if any(o['key'] == key for o in options):
        return key
    code = _text(line.get('itemCode'), 60).upper()
    if re.fullmatch(r'[A-Z0-9-]{5,}', code) and sum(c.isdigit() for c in code) >= 4:
        hits = [o['key'] for o in options
                if re.search(rf'(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])', o['key'])]
        if len(hits) == 1:
            return hits[0]
    return None


_NOISE = {'MM', 'MTR', 'WITH', 'FOR', 'AND'}


def _tokens(text):
    s = item_key(text).replace("'", '')
    return ({w for w in re.findall(r'[A-Z]{2,}', s) if w not in _NOISE},
            [float(n) for n in re.findall(r'\d+(?:\.\d+)?', s)])


def suggest_key(line, options):
    """The closest LPO line, for the office to confirm (None if nothing is close).
    Words by overlap; sizes by how near the nearest number is, because suppliers
    write 90 / 56MM where the LPO says 87.5 / 55MM."""
    words, numbers = _tokens(line.get('description'))
    if not words:
        return None
    best, best_score = None, 0.5
    for o in options:
        w2, n2 = _tokens(o['description'])
        if not words & w2:
            continue
        score = 2 * len(words & w2) / (len(words) + len(w2))
        if numbers and n2:
            near = [max(0.0, 1 - 5 * min(abs(n - m) / max(n, m, 1) for m in n2)) for n in numbers]
            score = 0.5 * score + 0.5 * sum(near) / len(near)
        elif numbers or n2:
            score *= 0.8
        if units_differ(line.get('unit'), o['unit']):
            score *= 0.8
        if score > best_score:
            best, best_score = o['key'], score
    return best


def match(lpo_number, lines):
    """For the detail panel: the LPO's lines, and per item the certain match and the suggestion."""
    number = resolve_lpo(lpo_number)
    rows = _lpo_rows(number) if number else []
    options = lpo_lines(rows[0]['line_items']) if rows else []
    out = []
    for ln in (lines if isinstance(lines, list) else [])[:MAX_LINES]:
        ln = ln if isinstance(ln, dict) else {}
        auto = auto_key(ln, options)
        out.append({'autoKey': auto, 'suggestedKey': auto or suggest_key(ln, options)})
    return {'lpoNumber': number, 'found': bool(rows), 'supplier': rows[0]['supplier_name'] if rows else '',
            'lpoLines': [{**o, 'ordered': None if o['ordered'] is None else _num(o['ordered'])} for o in options],
            'lines': out}


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

def get_engineer_by_token(token):
    if not token:
        return None
    return db.q_one("""SELECT id, name FROM employees
                       WHERE checkin_token = %s AND delivery_order_enabled = true""", (token,))


def set_access(employee_id, enabled):
    """Office switches the link on/off for one person. On mints a checkin_token
    if missing (the same token as their other links); off leaves it alone."""
    import time_entries_service as time_log

    employee_id = str(employee_id)
    row = db.q_one("SELECT id, name, checkin_token FROM employees WHERE id = %s", (employee_id,))
    if row is None:
        return None
    token = row['checkin_token']
    if enabled and not token:
        token = time_log.generate_token()
        db.execute("UPDATE employees SET checkin_token = %s WHERE id = %s", (token, employee_id))
    db.execute("UPDATE employees SET delivery_order_enabled = %s WHERE id = %s", (bool(enabled), employee_id))
    return {'employeeId': employee_id, 'name': row['name'],
            'deliveryOrderEnabled': bool(enabled), 'checkinToken': token}


# ---------------------------------------------------------------------------
# Saving scans
# ---------------------------------------------------------------------------

def pdf_pages(data):
    """PDF bytes -> [(jpeg, thumb)], one per page."""
    import fitz
    if len(data) > MAX_PDF_BYTES:
        raise DeliveryError('The PDF is too large (40 MB max). Split it and upload each part.')
    try:
        doc = fitz.open(stream=data, filetype='pdf')
    except Exception:
        raise DeliveryError('The PDF could not be opened')
    try:
        if doc.needs_pass:
            raise DeliveryError('The PDF is locked with a password')
        if doc.page_count > MAX_PAGES:
            raise DeliveryError(f'At most {MAX_PAGES} pages at a time. Split the PDF and upload each part.')
        out = []
        for page in doc:
            zoom = PHOTO_EDGE / max(page.rect.width, page.rect.height, 1)
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            out.append(_shrink(pix.tobytes('png')))
        return out
    finally:
        doc.close()


def _images(files):
    for _, data in files:
        if not data:
            raise DeliveryError('A photo is empty. Take it again.')
        if len(data) > MAX_PHOTO_BYTES:
            raise DeliveryError('A photo is too large')
    return [_shrink(data) for _, data in files]


def insert_order(cur, pages, lines=(), **cols):
    """One delivery order + its pages + items, inside the caller's transaction."""
    names = list(cols)
    cur.execute(f"""INSERT INTO delivery_orders ({', '.join(names)})
                    VALUES ({', '.join(['%s'] * len(names))}) RETURNING id""", [cols[n] for n in names])
    row = cur.fetchone()
    oid = row['id'] if isinstance(row, dict) else row[0]
    for seq, (big, thumb) in enumerate(pages):
        cur.execute("INSERT INTO delivery_order_pages (order_id, seq, data, thumb) VALUES (%s, %s, %s, %s)",
                    (oid, seq, Binary(big), Binary(thumb)))
    _insert_lines(cur, oid, lines)
    return oid


def _insert_lines(cur, order_id, lines):
    if lines:
        execute_values(cur, """INSERT INTO delivery_order_lines
                               (order_id, seq, item_code, description, unit, qty, lpo_item_key) VALUES %s""",
                       [(order_id, i, l['itemCode'], l['description'], l['unit'], l['qty'], l['lpoItemKey'])
                        for i, l in enumerate(lines)])


def upload(files):
    """Office upload: a PDF, or photos. files: [(name, bytes)]. Every page becomes a
    row at once; the background read then merges the pages of one delivery note."""
    files = [(n, d) for n, d in files if d]
    if not files:
        raise DeliveryError('Choose the scan (PDF or photos)')
    pages = []
    for name, data in files:
        if data[:5] == b'%PDF-' or (name or '').lower().endswith('.pdf'):
            pages += pdf_pages(data)
        else:
            pages += _images([(name, data)])
        if len(pages) > MAX_PAGES:
            raise DeliveryError(f'At most {MAX_PAGES} pages at a time')
    if sum(len(p[0]) for p in pages) > MAX_READ_BYTES:
        raise DeliveryError('Too much to read in one go. Split the scan and upload each part.')
    upload_id = uuid.uuid4().hex

    def write(conn):
        with conn.cursor() as cur:
            return [insert_order(cur, [p], added_by='office', upload_id=upload_id, upload_seq=i)
                    for i, p in enumerate(pages)]
    ids = db.transaction(write)
    _start(_read_upload, upload_id, ids)
    return {'uploadId': upload_id, 'pages': len(ids)}


def create_from_phone(engineer, fields, photos):
    if not photos:
        raise DeliveryError('Take a photo of the delivery note')
    if len(photos) > MAX_PHOTOS:
        raise DeliveryError(f'At most {MAX_PHOTOS} photos for one delivery note')
    site = _text(fields.get('site'), 120)
    if site not in labour_log.list_sites():
        raise DeliveryError('Choose the site')
    pages = _images(photos)

    def write(conn):
        with conn.cursor() as cur:
            return insert_order(cur, pages, added_by='employee', employee_id=str(engineer['id']), site=site,
                                note=_text(fields.get('note'), 500), upload_id=uuid.uuid4().hex)
    oid = db.transaction(write)
    _start(_read_order, oid, [oid])
    return oid


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _grouped(sql, ids):
    out = {}
    if ids:
        for r in db.q(sql, (list(ids),)):
            out.setdefault(r['order_id'], []).append(r)
    return out


def _lines_of(ids):
    return _grouped("""SELECT order_id, item_code, description, unit, qty, lpo_item_key
                       FROM delivery_order_lines WHERE order_id = ANY(%s) ORDER BY order_id, seq, id""", ids)


def _office_json(r, lines, pages, dups):
    return {'id': r['id'], 'supplier': r['supplier'], 'supplierTrn': r['supplier_trn'], 'doNo': r['do_no'],
            'reference': r['reference'], 'doDate': _iso(r['do_date']), 'receivedDate': _iso(r['received_date']),
            'lpoNumber': r['lpo_number'], 'site': r['site'], 'note': r['note'], 'officeNote': r['office_note'],
            'addedBy': r['added_by'], 'sentBy': r['employee_name'] or '', 'checked': r['checked'],
            'aiStatus': r['ai_status'], 'aiError': r['ai_error'], 'aiNotes': (r['ai_data'] or {}).get('notes', ''),
            'pageIds': [p['id'] for p in pages], 'duplicateOf': dups,
            'lines': [{'itemCode': l['item_code'], 'description': l['description'], 'unit': l['unit'],
                       'qty': _num(l['qty']), 'lpoItemKey': l['lpo_item_key']} for l in lines],
            'createdAt': _iso(r['created_at']), 'updatedAt': _iso(r['updated_at'])}


def list_all():
    """Everything the office page shows on the All tab, newest delivery first."""
    db.execute("""UPDATE delivery_orders SET ai_status = 'failed',
                         ai_error = 'The reading was interrupted. Press Read again, or type the details in.'
                  WHERE ai_status = 'pending' AND updated_at < now() - make_interval(mins => %s)""",
               (STALE_READ_MINUTES,))
    rows = db.q("""SELECT d.*, e.name AS employee_name FROM delivery_orders d
                   LEFT JOIN employees e ON e.id = d.employee_id
                   ORDER BY COALESCE(d.received_date, d.do_date, d.created_at::date) DESC, d.id DESC""")
    ids = [r['id'] for r in rows]
    lines = _lines_of(ids)
    pages = _grouped("SELECT id, order_id FROM delivery_order_pages WHERE order_id = ANY(%s) ORDER BY order_id, seq, id",
                     ids)
    by_tail = {}      # only compare papers whose number ends the same, not every pair
    for r in rows:
        if _norm_no(r['do_no']):
            by_tail.setdefault(_norm_no(r['do_no'])[-4:], []).append(r)
    orders = []
    for r in rows:
        near = by_tail.get(_norm_no(r['do_no'])[-4:], []) if r['do_no'] else []
        orders.append(_office_json(r, lines.get(r['id'], []), pages.get(r['id'], []),
                                   [o['id'] for o in near if _is_duplicate(r, o)]))
    return {'orders': orders, 'sites': labour_log.list_sites(),
            'lpos': [{'number': r['lpo_number'], 'supplier': r['supplier_name'], 'date': r['lpo_date'] or ''}
                     for r in db.q("""SELECT lpo_number, supplier_name, to_char(lpo_date, 'YYYY-MM-DD') AS lpo_date
                                      FROM lpo_records ORDER BY lpo_date DESC NULLS LAST, id DESC""")]}


def unchecked():
    """For the Dashboard: what is waiting for the office."""
    rows = db.q("SELECT id, supplier, created_at FROM delivery_orders WHERE NOT checked ORDER BY created_at DESC")
    return {'ids': [r['id'] for r in rows], 'newest': _iso(rows[0]['created_at']) if rows else '',
            'suppliers': sorted({r['supplier'] for r in rows if r['supplier']})}


def by_lpo():
    """LPOs with at least one delivery order filed: ordered / delivered / to come per item."""
    orders = db.q("""SELECT id, do_no, reference, do_date, lpo_number, checked FROM delivery_orders
                     WHERE lpo_number <> '' ORDER BY do_date NULLS LAST, id""")
    per_lpo = {}
    for o in orders:
        per_lpo.setdefault(o['lpo_number'], []).append(o)
    lines = _lines_of([o['id'] for o in orders])
    closed = {r['lpo_number'] for r in db.q("SELECT lpo_number FROM delivery_lpo_closed")}
    out = []
    for lpo in _lpo_rows():
        dos = per_lpo.get(lpo['lpo_number'])
        if not dos:
            continue
        items = {o['key']: {**o, 'delivered': 0.0, 'waiting': 0.0, 'unitNote': ''} for o in lpo_lines(lpo['line_items'])}
        loose = []
        for o in dos:
            for ln in lines.get(o['id'], []):
                item = items.get(ln['lpo_item_key'])
                if item is None:
                    loose.append({'orderId': o['id'], 'doNo': o['do_no'] or o['reference'],
                                  'description': ln['description'], 'unit': ln['unit'], 'qty': _num(ln['qty'])})
                    continue
                item['delivered' if o['checked'] else 'waiting'] += float(ln['qty'])
                if units_differ(ln['unit'], item['unit']):
                    item['unitNote'] = f"Delivered in {tidy_unit(ln['unit'])}, ordered in {item['unit']}"
        rows = []
        for it in items.values():
            left = None if it['ordered'] is None else round(it['ordered'] - it['delivered'], 3)
            rows.append({'key': it['key'], 'description': it['description'], 'unit': it['unit'],
                         'ordered': None if it['ordered'] is None else _num(it['ordered']),
                         'delivered': _num(it['delivered']), 'waiting': _num(it['waiting']),
                         'toCome': None if left is None else _num(max(left, 0)),
                         'extra': 0 if left is None else _num(max(-left, 0)), 'unitNote': it['unitNote']})
        out.append({'lpoNumber': lpo['lpo_number'], 'supplier': lpo['supplier_name'], 'project': lpo['project'] or '',
                    'lpoDate': lpo['lpo_date'] or '', 'closed': lpo['lpo_number'] in closed,
                    'complete': bool(rows) and all(r['toCome'] == 0 for r in rows),
                    'items': rows, 'unmatched': loose,
                    'orders': [{'id': o['id'], 'doNo': o['do_no'] or o['reference'], 'date': _iso(o['do_date']),
                                'checked': o['checked']} for o in dos]})
    return out


def set_lpo_closed(lpo_number, closed):
    if not _lpo_rows(lpo_number):
        return False
    if closed:
        db.execute("INSERT INTO delivery_lpo_closed (lpo_number) VALUES (%s) ON CONFLICT DO NOTHING", (lpo_number,))
    else:
        db.execute("DELETE FROM delivery_lpo_closed WHERE lpo_number = %s", (lpo_number,))
    return True


def get_page(page_id, thumb=False):
    col = 'COALESCE(thumb, data)' if thumb else 'data'
    row = db.q_one(f"SELECT {col} AS data, mime FROM delivery_order_pages WHERE id = %s", (int(page_id),))
    return (bytes(row['data']), row['mime']) if row else None


# ---- the engineer's side ----

def engineer_view(engineer):
    rows = db.q("""SELECT id, supplier, do_no, reference, site, note, checked, ai_status, created_at
                   FROM delivery_orders WHERE employee_id = %s AND added_by = 'employee'
                   ORDER BY created_at DESC LIMIT 40""", (str(engineer['id']),))
    staff = db.q_one("SELECT language FROM app_users WHERE employee_id = %s", (str(engineer['id']),))
    return {'name': engineer['name'], 'sites': labour_log.list_sites(),
            'language': staff['language'] if staff else 'en',
            'sent': [{'id': r['id'], 'supplier': r['supplier'], 'doNo': r['do_no'] or r['reference'], 'site': r['site'],
                      'note': r['note'], 'checked': r['checked'], 'reading': r['ai_status'] == 'pending',
                      'createdAt': _iso(r['created_at'])} for r in rows]}


def engineer_delete(engineer, order_id):
    """Their own, and only until the office checks it."""
    n = db.execute("""DELETE FROM delivery_orders WHERE id = %s AND employee_id = %s AND added_by = 'employee'
                      AND NOT checked""", (int(order_id), str(engineer['id'])))
    if not n:
        raise DeliveryError('This one can no longer be removed from the phone. Ask the office.')


# ---------------------------------------------------------------------------
# Office edits
# ---------------------------------------------------------------------------

# JSON field -> (column, longest text)
_FIELDS = {'supplier': ('supplier', 200), 'supplierTrn': ('supplier_trn', 30), 'doNo': ('do_no', 80),
           'reference': ('reference', 120), 'site': ('site', 120), 'note': ('note', 500),
           'officeNote': ('office_note', 500)}


def _clean_lines(raw):
    if not isinstance(raw, list) or len(raw) > MAX_LINES:
        raise DeliveryError('Bad items')
    out = []
    for l in raw:
        if not isinstance(l, dict):
            raise DeliveryError('Bad items')
        desc, code = _text(l.get('description'), 400), _text(l.get('itemCode'), 60)
        no_qty = str(l.get('qty') if l.get('qty') is not None else '').strip() == ''
        if not desc and not code and no_qty:
            continue
        if not desc:
            raise DeliveryError('Every item needs a description')
        qty = _qty(l.get('qty'))
        if qty is None or qty < 0:
            raise DeliveryError(f'Type the quantity as a number: {desc[:60]}')
        out.append({'itemCode': code, 'description': desc, 'unit': _text(l.get('unit'), 30), 'qty': qty,
                    'lpoItemKey': _text(l.get('lpoItemKey'), 2000) or None})
    return out


def update(order_id, changes):
    """Save the office's edits; {checked: true} marks it checked. False if it is gone."""
    order_id = int(order_id)
    sets, params = [], []
    for key, (col, limit) in _FIELDS.items():
        if key in changes:
            sets.append(f'{col} = %s')
            value = _text(changes[key], limit)
            params.append(re.sub(r'\D', '', value) if key == 'supplierTrn' else value)
    for key, col in (('doDate', 'do_date'), ('receivedDate', 'received_date')):
        if key in changes:
            sets.append(f'{col} = %s')
            params.append(_date(changes[key]))
    lines = _clean_lines(changes['lines']) if 'lines' in changes else None
    lpo = resolve_lpo(changes['lpoNumber']) if 'lpoNumber' in changes else None
    if lpo is not None:
        sets.append('lpo_number = %s')
        params.append(lpo)
        found = _lpo_rows(lpo) if lpo else []
        options = lpo_lines(found[0]['line_items']) if found else []
    if sets or lines is not None:
        sets.append('edited = true')
    checking = changes.get('checked')
    if checking is not None:
        sets.append('checked = %s')
        params.append(bool(checking))
    if not sets:
        raise DeliveryError('Nothing to change')

    def write(conn):
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if checking:   # two people ticking the same paper at once
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('delivery-order-check'))")
            cur.execute("SELECT ai_status, lpo_number FROM delivery_orders WHERE id = %s FOR UPDATE", (order_id,))
            row = cur.fetchone()
            if row is None:
                return False
            if checking and row['ai_status'] == 'pending':
                raise DeliveryError('Still being read. Wait a moment, then check it.')
            cur.execute(f"UPDATE delivery_orders SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                        params + [order_id])
            if lines is not None:
                cur.execute("DELETE FROM delivery_order_lines WHERE order_id = %s", (order_id,))
                _insert_lines(cur, order_id, lines)
            if lpo is not None and lpo != row['lpo_number']:
                _rematch(cur, order_id, options)
            if checking:
                _check_ready(cur, order_id, bool(changes.get('confirmDuplicate')))
            return True
    return db.transaction(write)


def _rematch(cur, order_id, options):
    """The LPO changed: drop links to lines the new LPO doesn't have, set the certain ones."""
    keys = {o['key'] for o in options}
    cur.execute("SELECT id, item_code, description, lpo_item_key FROM delivery_order_lines WHERE order_id = %s",
                (order_id,))
    for l in cur.fetchall():
        key = l['lpo_item_key'] if l['lpo_item_key'] in keys else auto_key(
            {'itemCode': l['item_code'], 'description': l['description']}, options)
        if key != l['lpo_item_key']:
            cur.execute("UPDATE delivery_order_lines SET lpo_item_key = %s WHERE id = %s", (key, l['id']))


def _check_ready(cur, order_id, confirmed):
    cur.execute("SELECT id, supplier, supplier_trn, do_no FROM delivery_orders WHERE id = %s", (order_id,))
    me = cur.fetchone()
    if not me['supplier']:
        raise DeliveryError('Type the supplier first')
    cur.execute("SELECT 1 FROM delivery_order_lines WHERE order_id = %s LIMIT 1", (order_id,))
    if cur.fetchone() is None:
        raise DeliveryError('Add the items first')
    if confirmed or not me['do_no']:
        return
    cur.execute("""SELECT id, supplier, supplier_trn, do_no FROM delivery_orders
                   WHERE checked AND id <> %s AND do_no <> ''""", (order_id,))
    if any(_is_duplicate(me, o) for o in cur.fetchall()):
        raise NeedsConfirm(f"{me['supplier']} {me['do_no']} is already checked once. "
                           'Counting it again would double the delivery.')


def delete(order_id):
    return db.execute("DELETE FROM delivery_orders WHERE id = %s", (int(order_id),)) > 0


def reread(order_id):
    row = db.q_one("SELECT checked, ai_status FROM delivery_orders WHERE id = %s", (int(order_id),))
    if row is None:
        return None
    if row['checked']:
        raise DeliveryError('It is checked. Un-check it first.')
    if row['ai_status'] != 'pending':
        db.execute("UPDATE delivery_orders SET ai_status = 'pending', ai_error = '', updated_at = now() WHERE id = %s",
                   (int(order_id),))
        _start(_read_order, int(order_id), [int(order_id)])
    return True


# ---------------------------------------------------------------------------
# AI read (background, non-fatal)
# ---------------------------------------------------------------------------

_STR = {"type": "string"}
_ITEM = {
    "type": "object",
    "properties": {"code": _STR, "description": _STR, "unit": _STR, "qty": {"type": "number"}},
    "required": ["code", "description", "unit", "qty"],
    "additionalProperties": False,
}
_NOTE_FIELDS = {
    "pages": {"type": "array", "items": {"type": "integer"}},
    "supplierName": _STR, "supplierTrn": _STR, "doNo": _STR, "reference": _STR, "doDate": _STR,
    "receivedDate": _STR, "lpoNo": _STR, "site": _STR,
    "items": {"type": "array", "items": _ITEM},
    "notes": _STR,
}
_SCHEMA = {
    "type": "object",
    "properties": {"deliveryOrders": {"type": "array", "items": {
        "type": "object", "properties": _NOTE_FIELDS, "required": list(_NOTE_FIELDS), "additionalProperties": False}}},
    "required": ["deliveryOrders"],
    "additionalProperties": False,
}

_PROMPT = """These are scanned or photographed delivery notes / delivery orders that suppliers gave our company, \
Newell Electromechanical Works L.L.C (Dubai), signed at site when the goods arrived. {how}

Transcribe exactly as printed or written; quantities go into our delivery records.
- pages: the page numbers this delivery note covers.
- supplierName: the company that delivered (letterhead), not Newell. supplierTrn: its 15-digit TRN, digits only, \
"" if absent or cut off. Newell's own TRN is 100280024900003; never return that one.
- doNo: the delivery note / D.O. number exactly as printed; "" if there is none. A job, sales order or customer \
number is NOT the delivery note number: put the job number (and "partial 1st" or similar) in reference instead.
- doDate: YYYY-MM-DD, the document's own date. UAE papers write the day first (05/12/2026 = 2026-12-05). "" if none.
- receivedDate: YYYY-MM-DD, only from a RECEIVED stamp or a handwritten date beside the receiver's signature; else "".
- lpoNo: our LPO / purchase order number (LPO No., Client PO No., Buyer's Order No.) as printed; "" if blank.
- site: one of [{sites}] only if it is written on the paper, else "".
- items: every item line in order. code: the item or product code column, "" if none. unit as printed (PCS, NOS, \
MTR...). qty: plain number. If a quantity was corrected by hand, use the corrected one and say so in notes.
- notes: short, only what matters: corrected quantities, items marked missing or damaged, unreadable parts. \
"" if nothing. Do not mention signatures, stamps or ticks."""


def _start(fn, arg, ids):
    def run():
        import anthropic
        try:
            fn(arg)
        except Exception as e:  # never let a background read take anything down
            print(f"delivery order read ({arg}) failed: {e}")
            if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
                msg = 'The AI key on this server is not valid. Type the details in, or press Read again on the live app.'
            elif isinstance(e, (anthropic.APIStatusError, anthropic.APIConnectionError)):
                msg = 'The AI service was busy. Press Read again in a few minutes, or type the details in.'
            else:
                msg = 'The paper could not be read. Type the details in.'
            try:
                db.execute("""UPDATE delivery_orders SET ai_status = 'failed', ai_error = %s, updated_at = now()
                              WHERE id = ANY(%s) AND ai_status = 'pending'""", (msg, list(ids)))
            except Exception:
                pass
    threading.Thread(target=run, daemon=True, name=f"delivery-order-{arg}").start()


def _ask(pages, split):
    """pages: [jpeg bytes]. -> the delivery notes found, as in _SCHEMA."""
    import anthropic
    api_key = os.getenv('ANTHROPIC_API_KEY', '')
    if not api_key:
        raise RuntimeError('No AI key on this server')
    content = []
    for i, data in enumerate(pages, 1):
        content.append({"type": "text", "text": f"Page {i}:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.standard_b64encode(data).decode('ascii')}})
    how = ('The pages usually hold SEVERAL different delivery notes, often from different suppliers. Return one entry '
           'per delivery note; pages that continue the same note (same number) go in one entry.' if split else
           'All the pages are ONE delivery note: return exactly one entry.')
    content.append({"type": "text", "text": _PROMPT.format(how=how, sites=', '.join(labour_log.list_sites()))})
    client = anthropic.Anthropic(api_key=api_key, max_retries=3)
    message, last_err = None, None
    for model in AI_MODELS:
        try:
            # Streamed: many pages of items can run past the plain-request timeout.
            with client.messages.stream(
                model=model, max_tokens=32000, messages=[{"role": "user", "content": content}],
                extra_body={"output_config": {"format": {"type": "json_schema", "schema": _SCHEMA}}},
            ) as stream:
                message = stream.get_final_message()
            break
        except anthropic.APIStatusError as e:
            last_err = e
            if getattr(e, 'status_code', None) not in (429, 500, 502, 503, 504, 529):
                raise
        except anthropic.APIConnectionError as e:
            last_err = e
    if message is None:
        raise last_err
    if message.stop_reason in ('refusal', 'max_tokens'):
        raise RuntimeError(f'stopped: {message.stop_reason}')
    text = next((b.text for b in message.content if b.type == 'text'), None)
    if not text:
        raise RuntimeError('empty answer')
    return json.loads(text)['deliveryOrders']


def _read_order(order_id):
    """One delivery note (a phone photo, or Read again)."""
    pages = db.q("SELECT data FROM delivery_order_pages WHERE order_id = %s ORDER BY seq, id", (order_id,))
    if not pages:
        db.execute("UPDATE delivery_orders SET ai_status = 'skipped' WHERE id = %s", (order_id,))
        return
    docs = _ask([bytes(p['data']) for p in pages], split=False)
    if not docs:
        raise RuntimeError('no delivery note found')
    doc = dict(docs[0], items=[i for d in docs for i in d['items']])
    context = _context()

    def write(conn):
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _fill(cur, order_id, doc, context)
    db.transaction(write)


def _read_upload(upload_id):
    pages = db.q("""SELECT p.data, d.upload_seq FROM delivery_orders d
                    JOIN delivery_order_pages p ON p.order_id = d.id
                    WHERE d.upload_id = %s ORDER BY d.upload_seq""", (upload_id,))
    docs = _ask([bytes(p['data']) for p in pages], split=True)
    # The page numbers Claude saw -> the upload's own (a page may have been deleted meanwhile).
    real = {i: p['upload_seq'] + 1 for i, p in enumerate(pages, 1)}
    apply_split(upload_id, [dict(d, pages=[real[n] for n in d['pages'] if n in real]) for d in docs])


def apply_split(upload_id, docs):
    """Merge one-page rows that are the same delivery note and fill them in, all in one
    transaction. A page the office already edited, checked or deleted is left alone."""
    context = _context()

    def write(conn):
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT id, upload_seq, edited, checked FROM delivery_orders
                           WHERE upload_id = %s ORDER BY upload_seq FOR UPDATE""", (upload_id,))
            rows = {r['upload_seq'] + 1: r for r in cur.fetchall()}
            used = {}     # page -> the row it ended up in
            for doc in docs:
                nums = [n for n in dict.fromkeys(doc.get('pages') or []) if n in rows]
                fresh = [n for n in nums if n not in used]
                if not nums:
                    continue
                if not fresh:     # two notes on one sheet: the second gets its own copy of the page
                    _fill(cur, _copy_order(cur, used[nums[0]], upload_id), doc, context)
                    continue
                touched = [n for n in fresh if rows[n]['edited'] or rows[n]['checked']]
                if touched:
                    used.update({n: rows[n]['id'] for n in fresh})
                    _fail(cur, [rows[n]['id'] for n in fresh if n not in touched],
                          f"This page looks like part of {doc.get('doNo') or 'another delivery note'}, which you already "
                          'edited. Delete this one if so, or press Read again.')
                    continue
                keep = rows[fresh[0]]['id']
                for seq, n in enumerate(fresh):
                    used[n] = keep
                    if rows[n]['id'] != keep:
                        cur.execute("UPDATE delivery_order_pages SET order_id = %s, seq = %s WHERE order_id = %s",
                                    (keep, seq, rows[n]['id']))
                        cur.execute("DELETE FROM delivery_orders WHERE id = %s", (rows[n]['id'],))
                _fill(cur, keep, doc, context)
            _fail(cur, [r['id'] for n, r in rows.items() if n not in used],
                  'No delivery note was found on this page. Type the details in, or delete it.')
            cur.execute("""UPDATE delivery_orders SET ai_status = 'skipped'
                           WHERE upload_id = %s AND ai_status = 'pending'""", (upload_id,))
    db.transaction(write)


def _fail(cur, ids, msg):
    if ids:
        cur.execute("""UPDATE delivery_orders SET ai_status = 'failed', ai_error = %s, updated_at = now()
                       WHERE id = ANY(%s) AND ai_status = 'pending' AND NOT edited AND NOT checked""", (msg, ids))


def _copy_order(cur, order_id, upload_id):
    new_id = insert_order(cur, [], added_by='office', upload_id=upload_id, upload_seq=999)
    cur.execute("""INSERT INTO delivery_order_pages (order_id, seq, mime, data, thumb)
                   SELECT %s, seq, mime, data, thumb FROM delivery_order_pages WHERE order_id = %s""", (new_id, order_id))
    return new_id


def _context():
    lpos = _lpo_rows()
    return {'items': {r['lpo_number']: r['line_items'] for r in lpos}, 'numbers': [r['lpo_number'] for r in lpos],
            'sites': labour_log.list_sites()}


def _fill(cur, order_id, doc, context):
    """Put what was read into the fields that are still empty. Never touches a checked one."""
    trn = re.sub(r'\D', '', str(doc.get('supplierTrn') or ''))
    trn = trn if len(trn) == 15 and trn != OUR_TRN else ''
    cur.execute("""UPDATE delivery_orders SET
                     supplier      = CASE WHEN supplier = '' THEN %s ELSE supplier END,
                     supplier_trn  = CASE WHEN supplier_trn = '' THEN %s ELSE supplier_trn END,
                     do_no         = CASE WHEN do_no = '' THEN %s ELSE do_no END,
                     reference     = CASE WHEN reference = '' THEN %s ELSE reference END,
                     lpo_number    = CASE WHEN lpo_number = '' THEN %s ELSE lpo_number END,
                     site          = CASE WHEN site = '' THEN %s ELSE site END,
                     do_date       = COALESCE(do_date, %s),
                     received_date = COALESCE(received_date, %s),
                     ai_data = %s, ai_status = 'done', ai_error = '', updated_at = now()
                   WHERE id = %s AND NOT checked RETURNING lpo_number""",
                (_text(doc.get('supplierName'), 200), trn, _text(doc.get('doNo'), 80), _text(doc.get('reference'), 120),
                 resolve_lpo(doc.get('lpoNo'), context['numbers']),
                 doc.get('site') if doc.get('site') in context['sites'] else '',
                 _date(doc.get('doDate'), strict=False), _date(doc.get('receivedDate'), strict=False),
                 json.dumps(doc), order_id))
    row = cur.fetchone()
    if row is None:
        return
    cur.execute("SELECT 1 FROM delivery_order_lines WHERE order_id = %s LIMIT 1", (order_id,))
    if cur.fetchone():
        return
    options = lpo_lines(context['items'].get(row['lpo_number']))
    lines = []
    for it in (doc.get('items') or [])[:MAX_LINES]:
        line = {'itemCode': _text(it.get('code'), 60), 'description': _text(it.get('description'), 400),
                'unit': _text(it.get('unit'), 30), 'qty': max(_qty(it.get('qty')) or 0, 0)}
        if line['description']:
            lines.append({**line, 'lpoItemKey': auto_key(line, options)})
    _insert_lines(cur, order_id, lines)
