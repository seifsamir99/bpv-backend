"""
Main Contractor Invoices: the /client-invoices page.

Every tax invoice Newell issued to a main contractor, with the actual PDF and a
copy of the cheque that paid it. Same rows as /projects (projects,
project_invoices, project_receipts), so nothing is entered twice; this module
adds the files, typed-in invoices, and cheques that pay several invoices.

Two kinds of site, never mixed (see project_service.invoice_mode):
  calculated  invoices are derived from the client's cumulative figure by
              project_service, and the app prints the PDF.
  recorded    the client's layout (trade lines, one-off deductions) is not what
              compute_interim does, so the figures are typed as issued and the
              PDF is uploaded.

Cheque copies: one cheque often pays several invoices, sometimes on two sites.
Each part is its own project_receipts row; the copy is stored once and shown on
every row of the same payment (same payment_group, or same client and cheque no).

Files are bytes in Postgres (project_files), like assistant_files. They are
fetched only by an unguessable token. The app itself has no login, so this stops
id guessing, nothing more.
"""

import io
import os
import re
import secrets

import psycopg2

import db
import project_service as ps
from project_service import ProjectError, _iso, _money

MAX_UPLOAD = 15 * 1024 * 1024
MAX_IMAGE_SIDE = 2200
FILE_KINDS = ('invoice', 'replaced', 'cheque', 'other')


class NeedsConfirm(ProjectError):
    """Unusual but possible; the page asks and re-sends with confirmed=true."""


# -- reading -----------------------------------------------------------------

def _file_json(r):
    return {'token': r['token'], 'kind': r['kind'], 'filename': r['filename'], 'mime': r['mime'],
            'size_bytes': r['size_bytes'], 'created_at': _iso(r.get('created_at'))}


def list_all():
    """Every client with its sites, invoices, payments and files."""
    projects = [ps._project_json(r) for r in db.q(
        "SELECT %s FROM projects WHERE archived = false ORDER BY code" % ps.PROJECT_COLS)]
    invoices = [ps._invoice_json(r) for r in db.q(
        "SELECT %s FROM project_invoices ORDER BY invoice_no::int DESC, id DESC" % ps.INVOICE_COLS)]
    receipts = [ps._receipt_json(r) for r in db.q(
        "SELECT %s FROM project_receipts ORDER BY receipt_date, id" % ps.RECEIPT_COLS)]
    files = db.q("""SELECT id, token, project_id, invoice_id, receipt_id, kind, filename, mime,
                           size_bytes, created_at FROM project_files ORDER BY id""")

    client_of = {p['id']: _client_key(p['client']) for p in projects}
    keys_of = {r['id']: _payment_keys(r, client_of.get(r['project_id'])) for r in receipts}
    copies = {}     # payment key -> {file id: file}
    for f in files:
        if f['kind'] == 'cheque':
            for key in keys_of.get(f['receipt_id'], ()):
                copies.setdefault(key, {})[f['id']] = f
    for r in receipts:
        found = {}
        for key in keys_of[r['id']]:
            found.update(copies.get(key, {}))
        r['files'] = [_file_json(found[k]) for k in sorted(found)]

    clients = {}
    for p in projects:
        invs = [i for i in invoices if i['project_id'] == p['id']]
        recs = [r for r in receipts if r['project_id'] == p['id']]
        for inv in invs:
            own = [f for f in files if f['invoice_id'] == inv['id']]
            inv['files'] = [_file_json(f) for f in own if f['kind'] == 'invoice']
            inv['replaced_files'] = [_file_json(f) for f in own if f['kind'] == 'replaced']
            inv['receipts'] = [r for r in recs if r['invoice_id'] == inv['id']]
            inv['received'] = round(sum(r['amount'] for r in inv['receipts']), 2)
            inv['balance'] = round(inv['payable'] - inv['received'], 2)
            inv['can_generate'] = inv['kind'] in ps.COMPUTED_KINDS
            inv['vat_warning'] = _vat_warning(inv, p)
        invoiced = sum(i['payable'] for i in invs)
        received = sum(r['amount'] for r in recs)
        clients.setdefault(client_of[p['id']], {'client': p['client'], 'sites': []})['sites'].append({
            'project': p, 'mode': ps.invoice_mode(invs), 'invoices': invs,
            'unallocated_receipts': [r for r in recs if not r['invoice_id']],
            'files': [_file_json(f) for f in files if f['project_id'] == p['id'] and f['kind'] == 'other'],
            'totals': {'invoiced': round(invoiced, 2), 'received': round(received, 2),
                       'owed': round(invoiced - received, 2)}})

    for c in clients.values():
        c['totals'] = {k: round(sum(s['totals'][k] for s in c['sites']), 2)
                       for k in ('invoiced', 'received', 'owed')}
    return list(clients.values())


def _vat_warning(inv, project):
    """An issued invoice is never changed, but a VAT line that is not the VAT
    rate is worth seeing. 1 dirham of slack covers rounding on old documents."""
    if inv['kind'] == 'unused':
        return ''
    rate = project['vat_pct']
    due = round(inv['payable'] * rate / (100 + rate), 2)
    if abs(due - inv['vat']) <= 1:
        return ''
    return 'VAT shown is {:,.2f}. {:g}% VAT inside {:,.2f} would be {:,.2f}.'.format(
        inv['vat'], rate, inv['payable'], due)


def _client_key(name):
    return re.sub(r'\s+', ' ', str(name or '')).strip().lower()


def _cheque_key(cheque_no):
    """020379 and 20379 are the same cheque. project_service.delete_receipt
    applies the same rule in SQL."""
    return re.sub(r'\s+', '', str(cheque_no or '')).lstrip('0').upper()


def _payment_keys(receipt, client):
    """What makes two receipt rows the same payment. A receipt with neither a
    group nor a cheque number is only itself."""
    keys = [('receipt', receipt['id'])]
    if receipt.get('payment_group'):
        keys.append(('group', receipt['payment_group']))
    if _cheque_key(receipt['cheque_no']):
        keys.append(('cheque', client, _cheque_key(receipt['cheque_no'])))
    return keys


# -- typed-in invoices -------------------------------------------------------

def _clean_recorded(project, data):
    no = str(data.get('invoice_no') or '').strip()
    if not re.fullmatch(r'\d{1,4}', no) or int(no) == 0:
        raise ProjectError("Invoice number must be a number, e.g. 29")
    if not data.get('invoice_date'):
        raise ProjectError("Invoice date is required")
    net = _money(data.get('total_ex_vat'))
    if net <= 0:
        raise ProjectError("Amount before VAT must be greater than zero")

    def blank(k):
        return data.get(k) is None or str(data.get(k)).strip() == ''

    vat = ps._r2(net * _money(project['vat_pct']) / 100) if blank('vat') else _money(data['vat'])
    payable = net + vat if blank('payable') else _money(data['payable'])
    if vat < 0:
        raise ProjectError("VAT can't be negative")
    if abs(net + vat - payable) > 1:
        raise ProjectError("Amount {:,.2f} + VAT {:,.2f} is {:,.2f}, not {:,.2f}. Check the figures "
                           "against the invoice.".format(net, vat, net + vat, payable))
    return {'invoice_no': '%02d' % int(no), 'ref_number': str(data.get('ref_number') or '').strip(),
            'invoice_date': data['invoice_date'], 'client_pc': str(data.get('client_pc') or '').strip(),
            'cumulative_work': _money(data.get('cumulative_work')), 'total_ex_vat': net, 'vat': vat,
            'payable': payable, 'note': str(data.get('note') or '').strip()}


def _read_upload(file):
    """Validate an upload before the transaction that stores it. None = no file."""
    if not file or not file.filename:
        return None
    return check_upload(file.filename, file.read(MAX_UPLOAD + 1))


def save_recorded(project_id, data, file=None, invoice_id=None):
    """Add (or, with invoice_id, correct) an invoice exactly as it was issued."""
    project = ps.get_project(project_id)
    if not project:
        raise ProjectError("Site not found")
    v = dict(_clean_recorded(project, data), project_id=project_id, id=invoice_id)
    upload = _read_upload(file)

    def fn(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (ps._LOCK_NS, int(project_id)))
            cur.execute("SELECT id, invoice_no, kind FROM project_invoices WHERE project_id = %s", (project_id,))
            rows = [dict(zip(('id', 'invoice_no', 'kind'), r)) for r in cur.fetchall()]
            if ps.invoice_mode(rows) == 'calculated':
                raise ProjectError("%s invoices are made from the client's certificate. "
                                   "Use that form instead." % project['code'])
            if any(int(r['invoice_no']) == int(v['invoice_no']) and r['id'] != invoice_id for r in rows):
                raise ProjectError("Invoice %s is already on %s" % (v['invoice_no'], project['code']))
            if invoice_id:
                if not any(r['id'] == invoice_id and r['kind'] == 'recorded' for r in rows):
                    raise ProjectError("Only a typed-in invoice can be edited")
                cur.execute(
                    """UPDATE project_invoices SET invoice_no=%(invoice_no)s, ref_number=%(ref_number)s,
                              invoice_date=%(invoice_date)s, client_pc=%(client_pc)s,
                              cumulative_work=%(cumulative_work)s, total_ex_vat=%(total_ex_vat)s,
                              vat=%(vat)s, payable=%(payable)s, note=%(note)s
                       WHERE id=%(id)s RETURNING id""", v)
            else:
                cur.execute(
                    """INSERT INTO project_invoices (project_id, invoice_no, ref_number, invoice_date, kind,
                              client_pc, cumulative_work, total_ex_vat, vat, payable, note)
                       VALUES (%(project_id)s, %(invoice_no)s, %(ref_number)s, %(invoice_date)s, 'recorded',
                               %(client_pc)s, %(cumulative_work)s, %(total_ex_vat)s, %(vat)s, %(payable)s,
                               %(note)s)
                       RETURNING id""", v)
            iid = cur.fetchone()[0]
            if upload:
                _replace_current(cur, iid)
                _insert_file(cur, project_id, 'invoice', upload, invoice_id=iid)
            return iid

    return ps.get_invoice(db.transaction(fn))


# -- cheques -----------------------------------------------------------------

def record_payment(data, file=None):
    """One cheque or transfer, split over one or more invoices.

    data: {receipt_date, cheque_no, bank, note, amount, confirmed,
           splits: [{project_id, invoice_id or None, amount}]}
    The parts must add up to the cheque. Everything, the copy included, is saved
    in one transaction or not at all."""
    amount = _money(data.get('amount'))
    if amount <= 0:
        raise ProjectError("Cheque amount must be greater than zero")
    if not data.get('receipt_date'):
        raise ProjectError("Date is required")
    splits = [(int(s['project_id']), int(s['invoice_id']) if s.get('invoice_id') else None,
               _money(s.get('amount'))) for s in data.get('splits') or []]
    splits = [s for s in splits if s[2] != 0]
    if not splits:
        raise ProjectError("Choose which invoice this cheque pays")
    if any(s[2] < 0 for s in splits):
        raise ProjectError("An invoice's share can't be negative")
    if len({s[:2] for s in splits}) != len(splits):
        raise ProjectError("The same invoice is listed twice")
    total = sum(s[2] for s in splits)
    if total != amount:
        raise ProjectError("The invoices add up to {:,.2f} but the cheque is {:,.2f}".format(total, amount))

    projects = {pid: ps.get_project(pid) for pid in {s[0] for s in splits}}
    if not all(projects.values()):
        raise ProjectError("Site not found")
    owners = {_client_key(p['client']) for p in projects.values()}
    if len(owners) != 1:
        raise ProjectError("One cheque can only pay invoices of one contractor")
    client = owners.pop()
    cheque_no = str(data.get('cheque_no') or '').strip()
    upload = _read_upload(file)
    group = secrets.token_hex(8) if len(splits) > 1 else ''

    def fn(conn):
        with conn.cursor() as cur:
            for pid in sorted(projects):    # sorted, so two saves can't deadlock on each other
                cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (ps._LOCK_NS, pid))
            for pid, iid, _ in splits:
                if iid:
                    cur.execute("SELECT 1 FROM project_invoices WHERE id = %s AND project_id = %s "
                                "AND kind <> 'unused'", (iid, pid))
                    if not cur.fetchone():
                        raise ProjectError("That invoice is not on this site")
            if not data.get('confirmed'):
                _check_unusual(cur, client, cheque_no, splits)
            ids = []
            for pid, iid, part in splits:
                cur.execute(
                    """INSERT INTO project_receipts (project_id, invoice_id, receipt_date, cheque_no, bank,
                                                     amount, note, payment_group)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (pid, iid, data['receipt_date'], cheque_no, str(data.get('bank') or '').strip(), part,
                     str(data.get('note') or '').strip(), group))
                ids.append(cur.fetchone()[0])
            if upload:
                _insert_file(cur, splits[0][0], 'cheque', upload, receipt_id=ids[0])
            return ids

    return db.transaction(fn)


def _check_unusual(cur, client, cheque_no, splits):
    problems = []
    if _cheque_key(cheque_no):
        cur.execute("""SELECT r.cheque_no, r.amount, p.client, p.code FROM project_receipts r
                       JOIN projects p ON p.id = r.project_id WHERE r.cheque_no <> ''""")
        same = ['{:,.2f} on {}'.format(a, code) for no, a, owner, code in cur.fetchall()
                if _cheque_key(no) == _cheque_key(cheque_no) and _client_key(owner) == client]
        if same:
            problems.append("Cheque %s is already recorded (%s)." % (cheque_no, ', '.join(same)))
    for _, iid, part in splits:
        if not iid:
            continue
        cur.execute("""SELECT i.invoice_no, i.payable - coalesce((SELECT sum(amount) FROM project_receipts
                              WHERE invoice_id = i.id), 0) FROM project_invoices i WHERE i.id = %s""", (iid,))
        no, left = cur.fetchone()
        if part > left:
            problems.append("Invoice {} has {:,.2f} left to pay, and this puts {:,.2f} on it."
                            .format(no, left, part))
    if problems:
        raise NeedsConfirm(' '.join(problems))


# -- files -------------------------------------------------------------------

def check_upload(filename, data):
    """(filename, mime, bytes) safe to store. The type comes from the content,
    never from the name, because the file is served back to a browser."""
    name = os.path.basename(str(filename or '').replace('\\', '/'))
    stem = re.sub(r'[\x00-\x1f"<>|:*?]', '', os.path.splitext(name)[0]).strip()[:120] or 'file'
    if not data:
        raise ProjectError("The file is empty")
    if len(data) > MAX_UPLOAD:
        raise ProjectError("The file is too large (15 MB at most)")
    if b'%PDF-' in data[:1024]:
        return stem + '.pdf', 'application/pdf', data
    return stem + '.jpg', 'image/jpeg', _shrink_image(data)


def _shrink_image(data):
    """A phone photo is 2-3 MB; a readable cheque copy is about a tenth of that."""
    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(data))
        if img.format not in ('JPEG', 'PNG', 'WEBP'):
            raise ValueError(img.format)
        img = ImageOps.exif_transpose(img)
        if img.mode in ('RGBA', 'LA', 'P'):     # transparent areas become white, not black
            img = img.convert('RGBA')
            flat = Image.new('RGB', img.size, 'white')
            flat.paste(img, mask=img.split()[-1])
            img = flat
        img = img.convert('RGB')
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        out = io.BytesIO()
        img.save(out, 'JPEG', quality=85, optimize=True)
        return out.getvalue()
    except Exception:
        raise ProjectError("Use a PDF, JPG, PNG or WebP file. An iPhone HEIC photo has to be saved as JPG first.")


def _replace_current(cur, invoice_id):
    """A version that went out is kept, only no longer the one to send."""
    cur.execute("UPDATE project_files SET kind = 'replaced' WHERE invoice_id = %s AND kind = 'invoice'",
                (invoice_id,))


def _insert_file(cur, project_id, kind, upload, invoice_id=None, receipt_id=None):
    filename, mime, data = upload
    cur.execute(
        """INSERT INTO project_files (token, project_id, invoice_id, receipt_id, kind, filename, mime,
                                      size_bytes, data)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING token, kind, filename, mime, size_bytes, created_at""",
        (secrets.token_urlsafe(24), project_id, invoice_id, receipt_id, kind, filename, mime, len(data),
         psycopg2.Binary(data)))
    cols = [d[0] for d in cur.description]
    return _file_json(dict(zip(cols, cur.fetchone())))


# kind -> (table the file hangs on, project_files column; None = the site itself)
_OWNER = {'invoice': ('project_invoices', 'invoice_id'), 'replaced': ('project_invoices', 'invoice_id'),
          'cheque': ('project_receipts', 'receipt_id'), 'other': ('projects', None)}


def add_file(kind, owner_id, filename, data):
    """Attach a file to an invoice, a payment ('cheque') or a site ('other')."""
    if kind not in FILE_KINDS or not owner_id:
        raise ProjectError("Nothing to attach this file to")
    table, column = _OWNER[kind]
    upload = check_upload(filename, data)

    def fn(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT %s FROM %s WHERE id = %%s FOR UPDATE"
                        % ('project_id' if column else 'id', table), (owner_id,))
            row = cur.fetchone()
            if not row:
                raise ProjectError("That invoice or payment no longer exists. Refresh the page.")
            if kind == 'invoice':
                _replace_current(cur, owner_id)
            return _insert_file(cur, row[0], kind, upload, **({column: owner_id} if column else {}))

    return db.transaction(fn)


def get_file(token):
    row = db.q_one("SELECT filename, mime, data FROM project_files WHERE token = %s", (token,))
    if not row:
        raise ProjectError("File not found")
    row['data'] = bytes(row['data'])
    return row


def delete_file(token):
    if not db.execute("DELETE FROM project_files WHERE token = %s", (token,)):
        raise ProjectError("File not found")
    return True
