"""
Materials Library: every material ever put on an LPO, in one searchable,
categorised list (/materials in bpv-frontend). Step 1 of letting site engineers
request materials from a link by picking from this list.

Where the data comes from
  lpo_records.line_items (jsonb), plus lpo_archive_lines (the older LPOs from the
  "LPOs" Google Sheet, see import_lpo_sheet.py). Each distinct description is one item, matched
  by item_key (the description upper-cased with spacing tidied), which never
  changes after the item is created. So the office can rename an item freely and
  the next LPO that uses the original wording still lands on the same item.

What is stored and what is derived
  Stored (the office owns these; a rebuild never touches them):
    name, unit, category, active, manual.
  Derived from lpo_records on every rebuild:
    times_ordered (number of LPOs it appears on), last_price (latest non-zero
    rate), last_supplier, last_lpo_number, last_lpo_date.
  Derived rather than incremented, so editing, re-saving or deleting an LPO can
  never make the counts drift.

"Remove" sets active = false instead of deleting, so the next rebuild doesn't
bring the item straight back. See directives/materials_library.md.
"""
import datetime
import re
from psycopg2.extras import execute_values
import db as pgdb

CATEGORIES = ['HVAC', 'Electrical', 'Plumbing & Drainage', 'Fire Fighting',
              'Fixings & Consumables', 'Other']

# First match wins, so the order matters: "FIRE DAMPER" must hit HVAC before
# Fire Fighting, and "INSULATION TAPE" / "COPPER CABLE LUGS" must hit Electrical
# before HVAC's INSULATION / COPPER. Only used when an item is first created;
# after that the category is the office's to change.
_CATEGORY_RULES = [
    ('Plumbing & Drainage', [
        r'\bVIALLI\b', r'\bPPR\b', r'\bPEX', r'HEPWORTH', r'\bUPVC\b', r'FLOOR TRAP',
        r'WATER HEATER', r'\bCOSMO', r'SITECH', r'\bGF\b', r'PVC GLUE', r'SOLVENT',
        r'PIPE LUBRICANT', r'GATE VALVE', r'ACCESS PLUG', r'\bPVC HP\b', r'\bDRAIN',
        r'\bPUMP\b', r'\bMIXER\b', r'\bFAUCET\b', r'\bWC\b']),
    ('Electrical', [
        r'\bWIRE\b', r'\bCABLE', r'CONDUIT', r'TERMINAL BOX', r'\bLUGS?\b', r'\bEARTH',
        r'COVER BOX', r'SPACER BAR', r'INSULATION TAPE', r'\bTRAY\b', r'BREAKER',
        r'\bMCB\b', r'\bMCCB\b', r'\bRCD\b', r'\bDB\b', r'TRUNKING', r'\bGLAND',
        r'\bSWITCH', r'\bLIGHT', r'\bLAMP\b', r'^COUPLING \d+ ?MM$',
        r'FEMALE ADAPTORS? WITH MALE BUSH']),
    ('HVAC', [
        r'DUCT', r'DAMPER', r'\bVCD\b', r'\bMSD\b', r'DIFFUSER', r'REGISTER', r'GRILLE',
        r'\b4?WSADB\b', r'\bSADB\b', r'\bSARB\b', r'\bSLD\d*\b', r'\bSLG\b', r'\bSLRB\b',
        r'\bDVR\b', r'DISC VALVE', r'ACCESS DOOR', r'\bVRF\b', r'\bDVMS\b', r'REFNET',
        r'Y-JOINT', r'INDOOR UNIT', r'\bAC UNIT\b', r'\bAHU\b', r'\bFCU', r'\bFAHU',
        r'PACKAGE AC', r'\bCOPPER\b', r'INSULATION', r'GULFOFLEX', r'XLPE SHEET',
        r'ALUGLASS', r'CLEATS?\b', r'FLANGE', r'\bFANS?\b', r'REMOTE CONTROLLER',
        r'BRAZING', r'STUCK UP PIN', r'\bGI RING\b', r'RUBBER MOUNT', r'THERMOSTAT']),
    ('Fire Fighting', [
        r'GROOVED', r'ERW GALVANIZED PIPE', r'\bSDT-', r'\bSDG-', r'PIPE HANGER',
        r'SPRINKLER', r'HOSE REEL', r'EXTINGUISHER', r'FIRE SEALANT', r'FIRESHIELD',
        r'\bFIRE\b']),
    ('Fixings & Consumables', [
        r'THREADED ROD', r'\bNUTS?\b', r'WASHER', r'UNIFIX', r'ANCHOR', r'SLOTTED CHANNEL',
        r'CLAMP', r'RIVET', r'\bBOLTS?\b', r'\bSCREWS?\b', r'CUTTING DISC', r'GLUE',
        r'FOAM TAPE', r'\bANKLE\b', r'\bANGLE\b', r'C CHANNEL', r'IDENTIFICATION LABEL',
        r'SEALANT', r'SILICON']),
]
_COMPILED = [(cat, [re.compile(p) for p in pats]) for cat, pats in _CATEGORY_RULES]

# Tried only when nothing above matched: generic words ("ELBOW", "PVC", "DRILL
# BIT") that would steal items from the specific rules if they came first, e.g.
# "COPPER ELBOW ... ACR" must stay HVAC. Added for the old LPO sheet (2026-12-07).
_FALLBACK_RULES = [
    ('HVAC', [r'\bGRILLS?\b', r'ATTENUATOR', r'\bACR\b', r'DEFLECTION', r'LINEAR BAR',
              r'\bAIR\b.*\b(SUPPLY|RETURN|EXHAUST)|\b(SUPPLY|RETURN|EXHAUST|FRESH) AIR\b',
              r'\b[SR]/?[SR]?LBG\b', r'\b[SREF]AD\b', r'\bMSFD\b', r'\bPRD\b', r'\bRLD\b',
              r'\bOBD\b', r'SQUARE TO ROUND', r'S-? ?DRIVE', r'\bVCDS?\b', r'410A|\bR-?32\b|GENETRON',
              r'REFRIGERANT', r'\bFOSTER\b', r'CANVAS', r'\d+(/\d+)?" ?X ?0?\.\d+ ?MM']),
    ('Electrical', [r'ISOLATOR', r'ENCLOSURE', r'\bMODULE\b', r'\bSWA\b', r'\bXLPE\b', r'^NCI\b',
                    r'\bPANEL\b', r'\bTPN\b', r'\bSOCKET OUTLET', r'\d+A\b.*\bSOCKET', r'\bMDB\b',
                    r'\bSMDB\b', r'TESTER', r'\bPLUG TOP', r'\bISOL\b', r'\bENCL', r'\bJ ?BOX',
                    r'GI BOX', r'\bSADDLE', r'FIRECEL', r'^\d+C ?X ?\d', r'\bSSO\b', r'KEYSTONE',
                    r'\bMEC\d', r'KOPEX', r'GI FLEXIBLE', r'CONNE ?CTOR', r'FISH PLATE']),
    ('Fixings & Consumables', [r'\bDRILL', r'\bBITS?\b', r'\bTAPE\b', r'HACKSAW', r'MARKER',
                               r'\bPEN\b', r'HAMMER', r'FISHER', r'HILTI', r'\bDIS[CK]\b',
                               r'BITUMEN', r'MASKING', r'\bROD\b', r'\bSDS\b', r'\bHSS\b',
                               r'MAP GAS', r'GREASE', r'COATING', r'PAINT', r'BRUSH', r'GLOVES?',
                               r'\bBLADE', r'SPANNER', r'WRENCH', r'LADDER', r'CONCRETE',
                               r'SPRAY', r'THINNER', r'CUTTER', r'PLIER', r'\bLEVEL\b',
                               r'SCREWDRIVER', r'\bWELD', r'LUBRICANT', r'PULLING SPRING',
                               r'THREAD BAR', r'SLOTTED ?CHANN', r'\bCORNER\b', r'PLASTIC PLUG',
                               r'[JU]NIFIX', r'SPANE ?R']),
    ('Plumbing & Drainage', [r'ELBOW', r'\bTEE\b', r'REDUC(ER|ING)', r'VALVE', r'\bNRV\b',
                             r'BIB ?COCK', r'NIPPLE', r'\bUNION\b', r'\bBUSH\b', r'ADAPTOR',
                             r'COUPLER', r'MANHOLE', r'ROMAFASER', r'MUPVC', r'\bSDR', r'\bSCH',
                             r'BRASS', r'PEGLER', r'GLASS ?LINED', r'\bGREEN\b', r'\bGREY\b',
                             r'\bPVC\b', r'\bPIPES?\b', r'\bBEND\b', r'END CAP', r'\bTAP\b',
                             r'\bTRAP\b', r'GULLY', r'\bWASTE\b', r'\bTANK\b', r'\bSOCKET\b',
                             r'CLEAN ?OUT', r'Y BRANCH', r'\bBRANCH\b', r'STRAINER',
                             r'CATCH ?BASIN', r'BACKING RING', r'GALLONS', r'\bHP\b']),
]
_COMPILED_FALLBACK = [(cat, [re.compile(p) for p in pats]) for cat, pats in _FALLBACK_RULES]

# Units are typed freely on LPOs (Nos / NOS / nos / No). Tidied once, when the
# item is created; anything not listed is kept exactly as typed.
_UNITS = {
    'NOS': 'Nos', 'NO': 'Nos', 'NO.': 'Nos', 'NUMBERS': 'Nos',
    'PCS': 'Pcs', 'PC': 'Pcs', 'PIECE': 'Pcs', 'PIECES': 'Pcs',
    'EA': 'Each', 'EACH': 'Each',
    'ROLL': 'Roll', 'ROLLS': 'Roll',
    'MTR': 'Mtr', 'MTRS': 'Mtr', 'M': 'Mtr', 'METER': 'Mtr', 'METRE': 'Mtr',
    'KG': 'Kg', 'KGS': 'Kg', 'BOX': 'Box', 'BOXES': 'Box', 'DRUM': 'Drum',
    'PKT': 'Pkt', 'PACKET': 'Pkt', 'LTH': 'Length', 'LNTH': 'Length', 'LENGTH': 'Length',
    'LENGTHS': 'Length',
    'SQ.MT': 'Sq.m', 'SQM': 'Sq.m', 'SQ.M': 'Sq.m', 'SQFT': 'Sqft', 'SQ.FT': 'Sqft',
    'SET': 'Set', 'SETS': 'Set', 'CTN': 'Ctn', 'CARTON': 'Ctn',
}

# Lines that are a service or a total, not something you can request from a store.
_SERVICE_UNITS = {'', 'LUMPSUM', 'LUMP SUM', 'LS', 'L.S', 'L.S.', 'LOT', 'JOB'}


def item_key(text):
    """The matching key for a description: upper case, spacing tidied, so
    "100X100, GI" and "100x100,GI" are the same item."""
    s = re.sub(r'\s+', ' ', str(text or '')).strip().upper()
    s = re.sub(r'\s*,\s*', ', ', s)
    return s.strip(' ,.-')


def guess_category(text):
    key = item_key(text)
    for rules in (_COMPILED, _COMPILED_FALLBACK):
        for cat, patterns in rules:
            if any(p.search(key) for p in patterns):
                return cat
    return 'Other'


def tidy_unit(unit):
    u = re.sub(r'\s+', ' ', str(unit or '')).strip()
    return _UNITS.get(u.upper(), u)


def _price(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _lpo_documents():
    """Every LPO, oldest first, from both sources:
      - lpo_records: the LPOs made in the app (from LPO-1714, Aug 2026);
      - lpo_archive_lines: the older LPOs typed into the "LPOs" Google Sheet
        (1014-1721, Aug 2025 - Aug 2026), imported by import_lpo_sheet.py. Only
        material lines were imported, and that sheet has no unit column on many
        tabs, so a blank unit there does NOT mean a service line.
    Yields (lpo_number, lpo_date, supplier, lines, blank_unit_is_service)."""
    docs = []
    for r in pgdb.q("""SELECT lpo_number, lpo_date, supplier_name, line_items
                         FROM lpo_records ORDER BY lpo_date NULLS FIRST, created_at, id"""):
        docs.append((r['lpo_date'], 1, len(docs), r['lpo_number'], r['supplier_name'],
                     [l for l in (r['line_items'] or []) if isinstance(l, dict)], True))
    archive = {}
    for r in pgdb.q("""SELECT lpo_number, lpo_date, supplier_name, description, unit, unit_price
                         FROM lpo_archive_lines ORDER BY id"""):
        doc = archive.setdefault(r['lpo_number'], (r['lpo_date'], r['supplier_name'], []))
        doc[2].append({'description': r['description'], 'unit': r['unit'],
                       'unit_price': r['unit_price']})
    for number, (date, supplier, lines) in archive.items():
        docs.append((date, 0, len(docs), number, supplier, lines, False))
    docs.sort(key=lambda d: (d[0] or datetime.date.min, d[1], d[2]))
    for _date, _src, _seq, number, supplier, lines, blank_is_service in docs:
        yield number, _date, supplier, lines, blank_is_service


def _stats_from_lpos():
    """Per item_key: what the LPOs say about it (app LPOs + the old LPO sheet)."""
    stats = {}
    for lpo_number, lpo_date, supplier, lines, blank_is_service in _lpo_documents():
        r = {'lpo_number': lpo_number, 'lpo_date': lpo_date, 'supplier_name': supplier}
        seen_here = set()  # oldest first, so later LPOs overwrite the "latest" fields
        for line in lines:
            unit = str(line.get('unit') or '').strip().upper()
            if unit in _SERVICE_UNITS and (unit or blank_is_service):
                continue
            desc = re.sub(r'\s+', ' ', str(line.get('description') or '')).strip()
            key = item_key(desc)
            if not key:
                continue
            s = stats.setdefault(key, {'times': 0, 'price': None, 'supplier': None,
                                       'lpo': None, 'date': None})
            if key not in seen_here:
                s['times'] += 1
                seen_here.add(key)
            # Newest wording and unit, used only if the item is new. Many old-sheet
            # lines have no unit, so a blank never wipes one seen earlier.
            s['name'] = desc
            s['unit'] = tidy_unit(line.get('unit')) or s.get('unit', '')
            price = _price(line.get('unit_price'))
            if price > 0:  # lump-sum LPOs carry 0 rates; keep the last real one
                s.update(price=round(price, 2), supplier=(r['supplier_name'] or '').strip(),
                         lpo=r['lpo_number'], date=r['lpo_date'])
            elif s['lpo'] is None:
                s.update(supplier=(r['supplier_name'] or '').strip(), lpo=r['lpo_number'],
                         date=r['lpo_date'])
    return stats


def rebuild_from_lpos():
    """Add any new LPO items to the library and refresh every item's derived
    figures. Never changes a name, unit, category or the Removed flag.
    Safe to run any number of times; returns {'added': n, 'items': total}."""
    stats = _stats_from_lpos()

    def write(conn):
        with conn.cursor() as cur:
            # Two LPO saves at once must not race each other here.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('materials_rebuild'))")
            added = 0
            if stats:
                # fetch=True: execute_values sends 100 rows per page and rowcount
                # only reports the last page, so count the RETURNING rows instead.
                added = len(execute_values(cur, """
                    INSERT INTO materials (item_key, name, unit, category)
                    VALUES %s ON CONFLICT (item_key) DO NOTHING RETURNING id""",
                    [(k, s['name'], s['unit'], guess_category(s['name'])) for k, s in stats.items()],
                    fetch=True))
                execute_values(cur, """
                    UPDATE materials m SET
                      times_ordered = v.times, last_price = v.price, last_supplier = v.supplier,
                      last_lpo_number = v.lpo, last_lpo_date = v.date, updated_at = now()
                    FROM (VALUES %s) AS v(item_key, times, price, supplier, lpo, date)
                    WHERE m.item_key = v.item_key
                      AND (m.times_ordered, m.last_price, m.last_supplier, m.last_lpo_number, m.last_lpo_date)
                          IS DISTINCT FROM (v.times, v.price, v.supplier, v.lpo, v.date)""",
                    [(k, s['times'], s['price'], s['supplier'], s['lpo'], s['date'])
                     for k, s in stats.items()],
                    template='(%s, %s::int, %s::numeric, %s, %s, %s::date)')
            # An item whose LPOs were all deleted stays in the library, with no history.
            cur.execute("""
                UPDATE materials SET times_ordered = 0, last_price = NULL, last_supplier = NULL,
                       last_lpo_number = NULL, last_lpo_date = NULL, updated_at = now()
                 WHERE NOT (item_key = ANY(%s)) AND last_lpo_number IS NOT NULL""",
                (list(stats.keys()),))
            cur.execute("SELECT count(*) FROM materials")
            return {'added': added, 'items': cur.fetchone()[0]}

    return pgdb.transaction(write)


_COLUMNS = """id, name, unit, category, active, manual, last_price, last_supplier,
              last_lpo_number, to_char(last_lpo_date, 'YYYY-MM-DD') AS last_lpo_date,
              times_ordered, created_at, updated_at"""


def _json(row):
    if row is None:
        return None
    return {
        'id': row['id'], 'name': row['name'], 'unit': row['unit'], 'category': row['category'],
        'active': row['active'], 'manual': row['manual'],
        'lastPrice': float(row['last_price']) if row['last_price'] is not None else None,
        'lastSupplier': row['last_supplier'], 'lastLpoNumber': row['last_lpo_number'],
        'lastLpoDate': row['last_lpo_date'], 'timesOrdered': row['times_ordered'],
    }


def list_items(include_removed=False):
    sql = f"SELECT {_COLUMNS} FROM materials"
    if not include_removed:
        sql += " WHERE active"
    sql += " ORDER BY category, lower(name)"
    return [_json(r) for r in pgdb.q(sql)]


def get_item(item_id):
    return _json(pgdb.q_one(f"SELECT {_COLUMNS} FROM materials WHERE id = %s", (item_id,)))


def _clean_category(category):
    category = (category or '').strip()
    if category not in CATEGORIES:
        raise ValueError(f"Unknown category: {category or '(blank)'}")
    return category


def add_item(name, unit='', category=None):
    """Add an item by hand. Raises ValueError if it is blank or already listed."""
    name = re.sub(r'\s+', ' ', str(name or '')).strip()
    if not name:
        raise ValueError('Item name is required')
    category = _clean_category(category) if category else guess_category(name)
    row = pgdb.q_one(
        """INSERT INTO materials (item_key, name, unit, category, manual)
           VALUES (%s, %s, %s, %s, true)
           ON CONFLICT (item_key) DO NOTHING RETURNING id""",
        (item_key(name), name, tidy_unit(unit), category))
    if not row:
        existing = pgdb.q_one("SELECT name, active FROM materials WHERE item_key = %s", (item_key(name),))
        where = '' if existing and existing['active'] else ' (it is removed: tick "Show removed" to restore it)'
        raise FileExistsError(f'"{existing["name"] if existing else name}" is already in the library{where}')
    return get_item(row['id'])


def update_item(item_id, changes):
    """Change name / unit / category / active. Returns the item, or None if not found."""
    sets, params = [], []
    if 'name' in changes:
        name = re.sub(r'\s+', ' ', str(changes['name'] or '')).strip()
        if not name:
            raise ValueError('Item name is required')
        sets.append('name = %s'); params.append(name)
    if 'unit' in changes:
        sets.append('unit = %s'); params.append(re.sub(r'\s+', ' ', str(changes['unit'] or '')).strip())
    if 'category' in changes:
        sets.append('category = %s'); params.append(_clean_category(changes['category']))
    if 'active' in changes:
        if not isinstance(changes['active'], bool):
            raise ValueError('active must be true or false')
        sets.append('active = %s'); params.append(changes['active'])
    if not sets:
        raise ValueError('Nothing to change')
    n = pgdb.execute(f"UPDATE materials SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                     (*params, item_id))
    return get_item(item_id) if n else None
