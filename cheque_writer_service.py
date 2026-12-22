"""Cheque Writer: print a cheque and make its BPV in the same step (/cheque-writer).

The office types a cheque once (book, payee, amount, date, purpose). Printing it
  * allocates a NEW BPV number (one voucher per cheque, the user's choice),
  * writes that voucher's single bpv_line_items row, so the PDC/CDC trackers,
    Cheque Release, Cheque Signatures ("not signed yet") and Projects (through
    project_code) see it at once with nothing else to do,
  * records the cheque in cheque_prints and moves the book to its next leaf,
all in one transaction, and returns the PDF to print on the leaf.

The signature and the stamp are never printed: the manager signs by hand.

The BPV number is allocated under a global advisory lock. That matters because
NewBPVService.create_voucher REPLACES a voucher whose number already exists
(its double-submit guard), so "read the next number, then create" could wipe a
voucher if two were made at once. create_voucher in turn refuses a number that a
printed cheque already holds, which covers /bpv suggesting the same number.

Dates: cheque_prints.cheque_date is a real date; the BPV line gets the
MM/DD/YYYY text the BPV form's date picker writes (utils/chequeDate.js), and the
voucher date is DD/MM/YYYY as typed on the form.

See directives/cheque_writer.md.
"""
import json
import re
from datetime import date, datetime, timedelta

import cheque_pdf
import db
import project_service

PURPOSES = {
    'supplier': 'Supplier payment',
    'salary': 'Salary',
    'loan': 'Loan / advance',
    'cash': 'Cash / petty cash',
}
KINDS = ('PDC', 'CDC')
_LAYOUT_FIELDS = ('date', 'payee', 'words1', 'words2', 'amount', 'acPayee', 'bearer')
# Fields added after the first layouts were saved: a layout without them gets these.
_FIELD_DEFAULTS = {
    'bearer': {'x': 6, 'y': 46, 'size': 11, 'show': False},
}


class ChequeError(Exception):
    """A refusal written for the user; api.py returns it verbatim."""


class DuplicateCheque(ChequeError):
    """The cheque number is already on a BPV line; the office may confirm it."""


def dubai_today():
    return (datetime.utcnow() + timedelta(hours=4)).date()


_ONES = project_service.ONES
_TENS = project_service.TENS


def _under1000(n):
    """537 -> 'Five Hundred And Thirty-Seven', the way the Chrysanth cheques read."""
    h, rest = n // 100, n % 100
    tail = (_TENS[rest // 10] + ('-' + _ONES[rest % 10] if rest % 10 else '')) if rest >= 20 else _ONES[rest]
    if h:
        return _ONES[h] + ' Hundred' + (' And ' + tail if tail else '')
    return tail


def amount_words(amount, prefix=''):
    """17537 -> 'Seventeen Thousand Five Hundred And Thirty-Seven Only';
    22046 -> 'Twenty-Two Thousand And Forty-Six Only'.

    No 'Dirhams': the leaf prints it. Fils: '... And Fifty Fils Only'; 0.50 -> 'Fifty Fils Only'.
    """
    x = project_service._money(amount)
    whole, fils = int(x), int(round((x - int(x)) * 100))
    parts, left = [], whole
    for unit, name in ((10**9, 'Billion'), (10**6, 'Million'), (10**3, 'Thousand'), (1, '')):
        chunk, left = left // unit, left % unit
        if chunk:
            # 22046 -> '... Thousand And Forty-Six' (RAK leaf printed by Chrysanth, 2026)
            joint = 'And ' if unit == 1 and chunk < 100 and parts else ''
            parts.append(joint + _under1000(chunk) + (' ' + name if name else ''))
    text = ' '.join(parts)
    if fils:
        text = (text + ' And ' if text else '') + _under1000(fils) + ' Fils'
    text = (text or 'Zero') + ' Only'
    return (prefix.strip() + ' ' + text).strip() if prefix else text


def kind_for(cheque_date):
    """A cheque dated after today is post-dated (PDC); today or earlier is current (CDC)."""
    return 'PDC' if cheque_date > dubai_today() else 'CDC'


def next_number(cheque_no):
    """'001245' -> '001246'; text that isn't a number gives ''."""
    s = str(cheque_no or '').strip()
    if not s.isdigit():
        return ''
    return str(int(s) + 1).zfill(len(s))


# ---------------------------------------------------------------------------
# Cheque books
# ---------------------------------------------------------------------------

def _book_json(r):
    return {
        'id': r['id'], 'bank': r['bank'], 'label': r['label'],
        'nextChequeNo': r['next_cheque_no'],
        'layout': {**{k: dict(v) for k, v in _FIELD_DEFAULTS.items()}, 'bold': True, **r['layout']},
        'offsetX': float(r['offset_x']), 'offsetY': float(r['offset_y']),
        'active': r['active'],
    }


def list_books():
    return [_book_json(r) for r in db.q("SELECT * FROM cheque_books ORDER BY id")]


def get_book(book_id):
    r = db.q_one("SELECT * FROM cheque_books WHERE id = %s", (book_id,))
    if not r:
        raise LookupError('Cheque book not found')
    return _book_json(r)


def _num(v, name):
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ChequeError("'%s' must be a number" % name)


def clean_layout(layout):
    """Keep only known keys, as numbers, so a bad save can't break printing."""
    if not isinstance(layout, dict):
        raise ChequeError('Layout must be an object')
    out = {'width': _num(layout.get('width'), 'width'),
           'height': _num(layout.get('height'), 'height')}
    if not (50 <= out['width'] <= 300 and 30 <= out['height'] <= 150):
        raise ChequeError('Cheque size must be between 50x30 and 300x150 mm')
    for f in _LAYOUT_FIELDS:
        src = layout.get(f) or _FIELD_DEFAULTS.get(f) or {}
        fld = {k: _num(src.get(k), '%s %s' % (f, k)) for k in ('x', 'y', 'size')}
        if 'width' in src:
            fld['width'] = _num(src['width'], f + ' width')
        if f == 'date':
            fld['style'] = 'boxes' if src.get('style') == 'boxes' else 'text'
            fld['pitch'] = _num(src.get('pitch', 5.6), 'date pitch')
            fld['groupGap'] = _num(src.get('groupGap', 0), 'date gap')
        if f == 'bearer':                  # off when the leaf has no "or the Bearer"
            fld['show'] = bool(src.get('show', False))
        if f == 'acPayee':                 # the crossing's slope, degrees (0 = level)
            fld['angle'] = _num(src.get('angle', 35), 'crossing angle')
            if not (-90 <= fld['angle'] <= 90):
                raise ChequeError('Crossing angle must be -90 to 90 degrees')
        if not (4 <= fld['size'] <= 20):
            raise ChequeError('Text size for %s must be 4 to 20' % f)
        out[f] = fld
    out['wordsPrefix'] = str(layout.get('wordsPrefix') or '')[:30]
    out['stars'] = bool(layout.get('stars', True))
    out['bold'] = bool(layout.get('bold', True))
    out['page'] = layout.get('page') if layout.get('page') in cheque_pdf.PAGES else 'a4-center'
    return out


def update_book(book_id, data):
    get_book(book_id)
    sets, params = [], []
    if 'layout' in data:
        sets.append('layout = %s::jsonb')
        params.append(json.dumps(clean_layout(data['layout'])))
    for key, col in (('offsetX', 'offset_x'), ('offsetY', 'offset_y')):
        if key in data:
            v = _num(data[key], key)
            if abs(v) > 50:
                raise ChequeError('A printer nudge over 50 mm is surely a typo')
            sets.append(col + ' = %s')
            params.append(v)
    if 'nextChequeNo' in data:
        sets.append('next_cheque_no = %s')
        params.append(str(data['nextChequeNo'] or '').strip())
    if 'label' in data:
        sets.append('label = %s')
        params.append(str(data['label'] or '').strip())
    if 'active' in data:
        sets.append('active = %s')
        params.append(bool(data['active']))
    if sets:
        db.execute("UPDATE cheque_books SET %s, updated_at = now() WHERE id = %%s" % ', '.join(sets),
                   tuple(params) + (book_id,))
    return get_book(book_id)


# ---------------------------------------------------------------------------
# Printing
# ---------------------------------------------------------------------------

def _parse_date(text):
    try:
        return datetime.strptime(str(text).strip(), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        raise ChequeError('Pick the cheque date')


def _validate(data):
    payee = re.sub(r'\s+', ' ', str(data.get('payee') or '')).strip()
    if not payee:
        raise ChequeError('Type who the cheque is to')
    if len(payee) > 120:
        raise ChequeError('The payee name is too long for the leaf')
    amount = project_service._money(data.get('amount'))
    if amount <= 0:
        raise ChequeError('The amount must be more than zero')
    if amount >= 10**9:
        raise ChequeError('That amount is too large')
    cheque_no = str(data.get('chequeNo') or '').strip()
    if not cheque_no:
        raise ChequeError('Type the cheque number printed on the leaf')
    purpose = data.get('purpose')
    if purpose not in PURPOSES:
        raise ChequeError('Pick what the cheque is for')
    cheque_date = _parse_date(data.get('chequeDate'))
    kind = data.get('kind') or kind_for(cheque_date)
    if kind not in KINDS:
        raise ChequeError('Type must be PDC or CDC')
    description = str(data.get('description') or '').strip() or \
        ('%s - %s' % (PURPOSES[purpose], payee))
    project = (data.get('projectCode') or '').strip() or None
    return {'payee': payee, 'amount': amount, 'cheque_no': cheque_no, 'purpose': purpose,
            'cheque_date': cheque_date, 'kind': kind, 'description': description,
            'project_code': project, 'ac_payee': bool(data.get('acPayee', True))}


def print_cheque(data, printed_by=''):
    """Save the BPV + the print record; returns the print row (as JSON)."""
    try:
        book_id = int(data.get('bookId'))
    except (TypeError, ValueError):
        raise ChequeError('Pick the cheque book')
    c = _validate(data)
    confirm = bool(data.get('confirmDuplicate'))
    layout = get_book(book_id)['layout']
    try:      # refuse before saving: a cut-off amount in words makes the cheque invalid
        cheque_pdf.fit_words(layout, amount_words(c['amount'], layout.get('wordsPrefix', '')))
    except cheque_pdf.WordsDontFit as e:
        raise ChequeError(str(e))

    def fn(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('bpv_new_number'))")
            cur.execute("SELECT id, bank, next_cheque_no, active FROM cheque_books WHERE id = %s FOR UPDATE",
                        (book_id,))
            book = cur.fetchone()
            if not book:
                raise ChequeError('Cheque book not found')
            cur.execute("SELECT bpv_no, status FROM cheque_prints WHERE book_id = %s AND cheque_no = %s",
                        (book_id, c['cheque_no']))
            dup = cur.fetchone()
            if dup:
                raise ChequeError('Cheque %s of this book was already printed (BPV %s, %s). '
                                  'Use the next leaf.' % (c['cheque_no'], dup[0], dup[1]))
            if not confirm:
                cur.execute("""SELECT trim(bpv_no), company FROM bpv_line_items
                               WHERE trim(cheque_no) = %s LIMIT 1""", (c['cheque_no'],))
                hit = cur.fetchone()
                if hit:
                    raise DuplicateCheque('Cheque no. %s is already on BPV %s (%s). Print anyway?'
                                          % (c['cheque_no'], hit[0], hit[1]))
            cur.execute(r"""SELECT COALESCE(MAX(trim(bpv_no)::int), 0) + 1
                            FROM bpv_line_items WHERE trim(bpv_no) ~ '^\d+$'""")
            bpv_no = str(cur.fetchone()[0])
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (bpv_no,))
            today = dubai_today()
            cur.execute("""INSERT INTO bpv_line_items
                           (bpv_no, date, type, sr_no, description, company, cheque_no,
                            cheque_date, debit, credit, project_code, purpose)
                           VALUES (%s,%s,%s,'1',%s,%s,%s,%s,%s,0,%s,%s)""",
                        (bpv_no, today.strftime('%d/%m/%Y'), c['kind'], c['description'], c['payee'],
                         c['cheque_no'], c['cheque_date'].strftime('%m/%d/%Y'), c['amount'],
                         c['project_code'], c['purpose']))
            cur.execute("""INSERT INTO cheque_prints
                           (book_id, cheque_no, bpv_no, kind, payee, amount, cheque_date, purpose,
                            description, project_code, ac_payee, printed_by)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (book_id, c['cheque_no'], bpv_no, c['kind'], c['payee'], c['amount'],
                         c['cheque_date'], c['purpose'], c['description'], c['project_code'],
                         c['ac_payee'], printed_by or ''))
            print_id = cur.fetchone()[0]
            _remember_payee(cur, c['payee'], c['purpose'], c['project_code'], c['ac_payee'], used=True,
                            description=str(data.get('description') or '').strip())
            nxt = next_number(c['cheque_no'])
            if nxt:
                cur.execute("UPDATE cheque_books SET next_cheque_no = %s, updated_at = now() WHERE id = %s",
                            (nxt, book_id))
            return print_id

    return get_print(db.transaction(fn))


def _print_json(r):
    return {
        'id': r['id'], 'bookId': r['book_id'], 'bank': r.get('bank', ''),
        'chequeNo': r['cheque_no'], 'bpvNo': r['bpv_no'], 'kind': r['kind'],
        'payee': r['payee'], 'amount': float(r['amount']),
        'chequeDate': r['cheque_date'].isoformat(), 'purpose': r['purpose'],
        'description': r['description'], 'projectCode': r['project_code'] or '',
        'acPayee': r['ac_payee'], 'status': r['status'],
        'printedAt': r['printed_at'].isoformat(), 'printedBy': r['printed_by'],
        'amountWords': amount_words(r['amount']),
    }


def get_print(print_id):
    r = db.q_one("""SELECT p.*, b.bank FROM cheque_prints p JOIN cheque_books b ON b.id = p.book_id
                    WHERE p.id = %s""", (print_id,))
    if not r:
        raise LookupError('Printed cheque not found')
    return _print_json(r)


def list_prints(limit=200):
    rows = db.q("""SELECT p.*, b.bank FROM cheque_prints p JOIN cheque_books b ON b.id = p.book_id
                   ORDER BY p.id DESC LIMIT %s""", (int(limit),))
    return [_print_json(r) for r in rows]


def void_print(print_id):
    """A spoiled leaf: mark the print void and take its line off the BPV.

    The leaf's number stays used (it is printed on the paper), so the book does
    not go back. Only the line with this cheque number is removed, in case the
    voucher was edited on /bpv to carry more.
    """
    def fn(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT bpv_no, cheque_no, status FROM cheque_prints WHERE id = %s FOR UPDATE",
                        (print_id,))
            row = cur.fetchone()
            if not row:
                raise LookupError('Printed cheque not found')
            if row[2] == 'void':
                raise ChequeError('That cheque is already void')
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (row[0],))
            cur.execute("""DELETE FROM bpv_line_items WHERE trim(bpv_no) = %s AND trim(cheque_no) = %s""",
                        (row[0], row[1]))
            cur.execute("UPDATE cheque_prints SET status = 'void', voided_at = now() WHERE id = %s",
                        (print_id,))
    db.transaction(fn)
    return get_print(print_id)


def print_payload(print_id):
    """What generate_cheque needs to (re)print a cheque on its book's current layout."""
    p = get_print(print_id)
    book = get_book(p['bookId'])
    return book, {
        'payee': p['payee'], 'amount': p['amount'], 'chequeDate': p['chequeDate'],
        'acPayee': p['acPayee'], 'words': amount_words(p['amount'], book['layout'].get('wordsPrefix', '')),
    }


def sample_payload(book):
    return {'payee': 'Sample Supplier Trading L.L.C', 'amount': 128450.75,
            'chequeDate': dubai_today().isoformat(), 'acPayee': True,
            'words': amount_words(128450.75, book['layout'].get('wordsPrefix', ''))}


def payees():
    """Pay-to suggestions: saved payees first (most used), then names already on BPV lines."""
    saved = [r['name'] for r in db.q(
        "SELECT name FROM cheque_payees ORDER BY times_used DESC, last_used DESC NULLS LAST, name")]
    seen = {n.lower() for n in saved}
    rows = db.q("""SELECT trim(company) AS name, count(*) AS n FROM bpv_line_items
                   WHERE trim(company) <> '' GROUP BY trim(company) ORDER BY n DESC, name LIMIT 600""")
    return saved + [r['name'] for r in rows if r['name'].lower() not in seen]


# ---------------------------------------------------------------------------
# Saved payees: a name with what it's for, its site and the crossing
# ---------------------------------------------------------------------------

def _payee_json(r):
    return {'id': r['id'], 'name': r['name'], 'purpose': r['purpose'],
            'projectCode': r['project_code'] or '', 'acPayee': r['ac_payee'],
            'description': r.get('description') or '',
            'timesUsed': r['times_used'],
            'lastUsed': r['last_used'].isoformat() if r['last_used'] else None}


def _remember_payee(cur, name, purpose, project_code, ac_payee, used, description=''):
    """Insert or update by name (case ignored); a print also counts a use.
    An empty description keeps the one already saved."""
    cur.execute("""INSERT INTO cheque_payees (name, purpose, project_code, ac_payee, times_used, last_used,
                                              description)
                   VALUES (%s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, %s)
                   ON CONFLICT ((lower(name))) DO UPDATE SET
                     name = EXCLUDED.name, purpose = EXCLUDED.purpose,
                     project_code = EXCLUDED.project_code, ac_payee = EXCLUDED.ac_payee,
                     description = COALESCE(NULLIF(EXCLUDED.description, ''), cheque_payees.description),
                     times_used = cheque_payees.times_used + EXCLUDED.times_used,
                     last_used = COALESCE(EXCLUDED.last_used, cheque_payees.last_used)
                   RETURNING *""",
                (name, purpose, project_code, ac_payee, 1 if used else 0, used, description or ''))
    return cur.fetchone()


def list_saved_payees():
    return [_payee_json(r) for r in db.q(
        "SELECT * FROM cheque_payees ORDER BY times_used DESC, last_used DESC NULLS LAST, name")]


def save_payee(data):
    """'Save supplier' without printing."""
    name = re.sub(r'\s+', ' ', str(data.get('name') or '')).strip()
    if not name:
        raise ChequeError('Type the name first')
    purpose = data.get('purpose') or 'supplier'
    if purpose not in PURPOSES:
        raise ChequeError('Unknown purpose')
    project = (data.get('projectCode') or '').strip() or None

    def fn(conn):
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            return _payee_json(_remember_payee(cur, name, purpose, project,
                                               bool(data.get('acPayee', True)), used=False,
                                               description=str(data.get('description') or '').strip()))
    return db.transaction(fn)


def recent_descriptions(limit=40):
    """The latest distinct BPV line descriptions, newest first, to pick from and edit."""
    return [r['d'] for r in db.q("""
        SELECT trim(description) AS d, max(id) AS last FROM bpv_line_items
        WHERE trim(description) <> '' GROUP BY trim(description)
        ORDER BY last DESC LIMIT %s""", (limit,))]


def delete_payee(payee_id):
    if not db.q_one("DELETE FROM cheque_payees WHERE id = %s RETURNING id", (payee_id,)):
        raise LookupError('Saved payee not found')
    return {'id': payee_id}


def is_printed_bpv(cur, bpv_no):
    """True when a printed (not void) cheque holds this BPV number. Used by create_voucher."""
    cur.execute("SELECT 1 FROM cheque_prints WHERE bpv_no = %s AND status = 'printed' LIMIT 1", (bpv_no,))
    return cur.fetchone() is not None
