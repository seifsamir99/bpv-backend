"""
Material Requests: site engineers order from the Materials Library.

Flow (the user's, 2026-12-08): an engineer picks items + quantities on his phone
(bpv-checkin /materials/<token>) and sends -> the office sees it on
/material-requests -> the office downloads a PLAIN material list PDF (no
letterhead, no prices) and sends it to suppliers for a quotation -> the supplier
quotes -> the office makes the LPO on /lpo as usual. A request never becomes
an LPO by itself: engineers don't know prices, and prices change.

Access: the engineer's own checkin_token (the one his /checkin and /crew links
use), gated on employees.material_request_enabled, which the office switches
per person on /employees. Nothing priced ever leaves this module on the public
side: catalogue() selects id/name/unit/category only, and never goes through
materials_service.list_items(), which returns last price / supplier / LPO.

Tables: material_requests, material_request_lines, material_request_counter
(execution/migrate_material_requests.py). See directives/material_requests.md.
"""
import io
import re
from datetime import datetime

from psycopg2.extras import RealDictCursor, execute_values

import db
import materials_service

STATUSES = ('new', 'sent', 'done', 'rejected')
MAX_LINES = 200
MAX_TEXT = 300


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

def get_engineer_by_token(token):
    """Who is behind a material-request link, or None (switch off / unknown)."""
    if not token:
        return None
    return db.q_one(
        """SELECT id, name FROM employees
           WHERE checkin_token = %s AND material_request_enabled = true""",
        (token,))


def set_access(employee_id, enabled):
    """Office switches the link on/off for one person. Turning it on mints a
    checkin_token if missing (the same token as his /checkin link); turning it
    off leaves the token alone, so his other links keep working."""
    import time_entries_service as time_log

    employee_id = str(employee_id)
    row = db.q_one("SELECT id, name, checkin_token FROM employees WHERE id = %s", (employee_id,))
    if row is None:
        return None
    token = row['checkin_token']
    if enabled and not token:
        token = time_log.generate_token()
        db.execute("UPDATE employees SET checkin_token = %s WHERE id = %s", (token, employee_id))
    db.execute("UPDATE employees SET material_request_enabled = %s WHERE id = %s",
               (bool(enabled), employee_id))
    return {'employeeId': employee_id, 'name': row['name'],
            'materialRequestEnabled': bool(enabled), 'checkinToken': token}


# ---------------------------------------------------------------------------
# Engineer side (public, reduced payloads)
# ---------------------------------------------------------------------------

def catalogue():
    """The library as the engineer sees it: NO price, supplier or LPO fields."""
    rows = db.q("""SELECT id, name, unit, category FROM materials
                   WHERE active ORDER BY category, lower(name)""")
    return [{'id': r['id'], 'name': r['name'], 'unit': r['unit'] or '',
             'category': r['category']} for r in rows]


def _clean_text(v, limit=MAX_TEXT):
    return re.sub(r'\s+', ' ', str(v or '')).strip()[:limit]


def _qty(v):
    try:
        q = float(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return None
    return q if q > 0 else None


def _next_request_no(cur):
    cur.execute("""UPDATE material_request_counter SET value = value + 1
                   WHERE id = 1 RETURNING value""")
    return f"MR-{cur.fetchone()[0]:04d}"


def create(engineer, site, note, lines):
    """Save one request. lines: [{materialId} | {description, unit, category}, qty, brand?].
    Library lines take name + unit from `materials` (so a tampered payload
    can't rename them). A typed line ("Not in the list?") is also added to the
    Materials Library (manual=true, in the category the engineer picked) in the
    same transaction, so the next engineer finds it; if the library already has
    it, the line is linked to that item instead. Returns {id, requestNo}."""
    if not isinstance(lines, list) or not lines:
        raise ValueError('Add at least one item')
    if len(lines) > MAX_LINES:
        raise ValueError(f'At most {MAX_LINES} items in one request')
    site = _clean_text(site, 120)
    if not site:
        raise ValueError('Choose the site')

    ids = []
    for ln in lines:
        if not isinstance(ln, dict):
            raise ValueError('Bad item')
        if ln.get('materialId') not in (None, ''):
            try:
                ids.append(int(ln['materialId']))
            except (TypeError, ValueError):
                raise ValueError('Bad item')
    known = {}
    if ids:
        known = {r['id']: r for r in db.q(
            "SELECT id, name, unit FROM materials WHERE id = ANY(%s)", (ids,))}

    rows = []
    for ln in lines:
        qty = _qty(ln.get('qty'))
        if qty is None:
            raise ValueError('Every item needs a quantity above 0')
        if ln.get('materialId') not in (None, ''):
            m = known.get(int(ln['materialId']))
            if not m:
                raise ValueError('An item is no longer in the list; remove it and try again')
            # The library has no unit for some old LPO items: the engineer may
            # type one for this request (it never changes a unit the library has).
            unit = m['unit'] or materials_service.tidy_unit(_clean_text(ln.get('unit'), 30))
            rows.append((m['id'], m['name'], unit, qty, None, _clean_text(ln.get('brand'), 80)))
        else:
            desc = _clean_text(ln.get('description'))
            if len(desc) < 2:
                raise ValueError('Type a description for every item you added by hand')
            cat = (ln.get('category') or '').strip()
            if cat and cat not in materials_service.CATEGORIES:
                raise ValueError(f'Unknown category: {cat}')
            # An older phone page sends no category: guess it, like an LPO item.
            rows.append(('typed', desc, materials_service.tidy_unit(_clean_text(ln.get('unit'), 30)),
                         qty, cat or materials_service.guess_category(desc), _clean_text(ln.get('brand'), 80)))

    def write(conn):
        with conn.cursor() as cur:
            lines_out = []
            for mid, desc, unit, qty, cat, brand in rows:
                added = False
                if mid == 'typed':
                    mid = None
                    key = materials_service.item_key(desc)
                    cur.execute("""INSERT INTO materials (item_key, name, unit, category, manual)
                                   VALUES (%s, %s, %s, %s, true)
                                   ON CONFLICT (item_key) DO NOTHING RETURNING id""",
                                (key, desc, unit, cat))
                    got = cur.fetchone()
                    if got:
                        mid, added = got[0], True
                    else:
                        # Already in the library. Link to it unless the office
                        # removed it (then it stays a typed line, not re-added).
                        cur.execute("SELECT id, active FROM materials WHERE item_key = %s", (key,))
                        found = cur.fetchone()
                        if found and found[1]:
                            mid = found[0]
                lines_out.append((mid, desc, unit, qty, added, brand))
            request_no = _next_request_no(cur)
            cur.execute("""INSERT INTO material_requests (request_no, employee_id, engineer_name, site, note)
                           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                        (request_no, str(engineer['id']), engineer['name'] or '', site,
                         _clean_text(note, 1000)))
            rid = cur.fetchone()[0]
            execute_values(cur, """INSERT INTO material_request_lines
                                   (request_id, seq, material_id, description, unit, qty, added_by_engineer, brand)
                                   VALUES %s""",
                           [(rid, i, mid, d, u, q, a, b) for i, (mid, d, u, q, a, b) in enumerate(lines_out)])
            return {'id': rid, 'requestNo': request_no}
    return db.transaction(write)


def _num(v):
    f = float(v)
    return int(f) if f.is_integer() else f


def _lines_for(request_ids):
    if not request_ids:
        return {}
    out = {}
    for r in db.q("""SELECT id, request_id, material_id, description, unit, qty, added_by_engineer, brand
                     FROM material_request_lines WHERE request_id = ANY(%s)
                     ORDER BY request_id, seq, id""", (list(request_ids),)):
        out.setdefault(r['request_id'], []).append({
            'id': r['id'], 'materialId': r['material_id'], 'description': r['description'],
            'unit': r['unit'], 'qty': _num(r['qty']), 'inLibrary': r['material_id'] is not None,
            'addedByEngineer': r['added_by_engineer'], 'brand': r['brand'] or ''})
    return out


def list_for_engineer(employee_id, limit=20):
    """His own recent requests: items and status only (no office note, no LPO no.)."""
    reqs = db.q("""SELECT id, request_no, site, note, status, created_at FROM material_requests
                   WHERE employee_id = %s ORDER BY created_at DESC LIMIT %s""",
                (str(employee_id), limit))
    lines = _lines_for([r['id'] for r in reqs])
    return [{'requestNo': r['request_no'], 'site': r['site'], 'note': r['note'],
             'status': r['status'], 'createdAt': r['created_at'].isoformat(),
             'items': [{'description': l['description'], 'unit': l['unit'], 'qty': l['qty'], 'brand': l['brand']}
                       for l in lines.get(r['id'], [])]}
            for r in reqs]


# ---------------------------------------------------------------------------
# Office side
# ---------------------------------------------------------------------------

def _office_json(r, lines):
    return {'id': r['id'], 'requestNo': r['request_no'], 'employeeId': r['employee_id'],
            'engineerName': r['engineer_name'], 'site': r['site'], 'note': r['note'],
            'status': r['status'], 'officeNote': r['office_note'], 'lpoNumber': r['lpo_number'],
            'createdAt': r['created_at'].isoformat(), 'updatedAt': r['updated_at'].isoformat(),
            'items': lines}


def list_all(status=None):
    if status and status not in STATUSES:
        raise ValueError('Unknown status')
    sql = "SELECT * FROM material_requests"
    params = ()
    if status:
        sql += " WHERE status = %s"
        params = (status,)
    reqs = db.q(sql + " ORDER BY created_at DESC LIMIT 500", params)
    lines = _lines_for([r['id'] for r in reqs])
    counts = {s: 0 for s in STATUSES}
    for r in db.q("SELECT status, count(*) AS n FROM material_requests GROUP BY status"):
        counts[r['status']] = r['n']
    return {'requests': [_office_json(r, lines.get(r['id'], [])) for r in reqs],
            'counts': counts}


def get(request_id):
    r = db.q_one("SELECT * FROM material_requests WHERE id = %s", (request_id,))
    if not r:
        return None
    return _office_json(r, _lines_for([r['id']]).get(r['id'], []))


def update(request_id, changes):
    """Office edits: status, officeNote, lpoNumber, and `items` = the full list of
    lines to keep, each {id, qty, brand?} (a line left out is removed; brand is
    changed only when sent). Returns the request."""
    sets, params = [], []
    if 'status' in changes:
        if changes['status'] not in STATUSES:
            raise ValueError('Unknown status')
        sets.append('status = %s'); params.append(changes['status'])
    if 'officeNote' in changes:
        sets.append('office_note = %s'); params.append(_clean_text(changes['officeNote'], 1000))
    if 'lpoNumber' in changes:
        sets.append('lpo_number = %s'); params.append(_clean_text(changes['lpoNumber'], 60))

    keep = None
    if 'items' in changes:
        if not isinstance(changes['items'], list) or not changes['items']:
            raise ValueError('A request needs at least one item')
        keep = []
        for it in changes['items']:
            qty = _qty((it or {}).get('qty'))
            if qty is None:
                raise ValueError('Every item needs a quantity above 0')
            brand = _clean_text(it['brand'], 80) if 'brand' in it else None
            keep.append((int(it['id']), qty, brand))

    def write(conn):
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id FROM material_requests WHERE id = %s FOR UPDATE", (request_id,))
            if not cur.fetchone():
                return False
            if sets:
                cur.execute(f"UPDATE material_requests SET {', '.join(sets)}, updated_at = now() "
                            "WHERE id = %s", (*params, request_id))
            if keep is not None:
                ids = [k[0] for k in keep]
                cur.execute("DELETE FROM material_request_lines WHERE request_id = %s AND NOT (id = ANY(%s))",
                            (request_id, ids))
                execute_values(cur, """UPDATE material_request_lines AS l
                                       SET qty = v.qty, brand = COALESCE(v.brand, l.brand)
                                       FROM (VALUES %s) AS v(id, qty, brand)
                                       WHERE l.id = v.id AND l.request_id = """ + str(int(request_id)),
                               keep, template='(%s::bigint, %s::numeric, %s::text)')
                cur.execute("UPDATE material_requests SET updated_at = now() WHERE id = %s", (request_id,))
            return True
    if not db.transaction(write):
        return None
    return get(request_id)


def delete(request_id):
    return db.execute("DELETE FROM material_requests WHERE id = %s", (request_id,)) > 0


def new_count():
    return db.q_one("SELECT count(*) AS n FROM material_requests WHERE status = 'new'")['n']


# ---------------------------------------------------------------------------
# The material list PDF that goes to suppliers
# ---------------------------------------------------------------------------

def material_list_pdf(request_id, line_ids=None):
    """A plain A4 list: SN | Description (+ "Brand: x" under it) | Unit | Qty. On purpose there is no
    letterhead, logo, company name, site, engineer or price: it is sent to
    suppliers to quote against. line_ids picks the ticked lines (None = all).
    Returns (pdf_bytes, request_no) or None if the request doesn't exist."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    req = get(request_id)
    if not req:
        return None
    items = req['items']
    if line_ids:
        wanted = {int(i) for i in line_ids}
        items = [l for l in items if l['id'] in wanted]
    if not items:
        raise ValueError('Tick at least one item')

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm,
                            title='Material List', author='')
    title = ParagraphStyle('t', fontName='Helvetica-Bold', fontSize=15, leading=19, spaceAfter=3)
    small = ParagraphStyle('s', fontName='Helvetica', fontSize=9, textColor=colors.HexColor('#475569'))
    cell = ParagraphStyle('c', fontName='Helvetica', fontSize=9.5, leading=12)
    head = ParagraphStyle('h', fontName='Helvetica-Bold', fontSize=9.5, leading=12,
                          textColor=colors.white)

    fmt_qty = lambda q: f"{q:,}" if isinstance(q, int) else f"{q:,.2f}".rstrip('0').rstrip('.')
    data = [[Paragraph(h, head) for h in ('SN', 'Description', 'Unit', 'Qty')]]
    for i, l in enumerate(items, 1):
        desc = _escape(l['description'])
        if l.get('brand'):
            desc += f"<br/><font color='#475569'>Brand: {_escape(l['brand'])}</font>"
        data.append([str(i), Paragraph(desc, cell),
                     Paragraph(_escape(l['unit'] or ''), cell), fmt_qty(l['qty'])])

    width = A4[0] - 30 * mm
    table = Table(data, colWidths=[12 * mm, width - 12 * mm - 24 * mm - 22 * mm, 24 * mm, 22 * mm],
                  repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#334155')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTSIZE', (0, 1), (-1, -1), 9.5),
        ('ALIGN', (0, 1), (0, -1), 'CENTER'),
        ('ALIGN', (3, 1), (3, -1), 'RIGHT'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f1f5f9')]),
        ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story = [Paragraph('Material List', title),
             Paragraph(f"{datetime.now().strftime('%d %b %Y')} &nbsp;&middot;&nbsp; {len(items)} items", small),
             Spacer(1, 6 * mm), table]
    doc.build(story)
    return buf.getvalue(), req['requestNo']


def _escape(s):
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def categories():
    return materials_service.CATEGORIES
