"""
Cheque signatures: has the manager signed this cheque yet?

A cheque is written in the office, then waits for the manager to come in and
sign it. The office sometimes forgot to hand it over and a supplier came to
collect a cheque that was never signed. Every cheque that is not signed yet
is shown on the Dashboard (Needs attention, can't be dismissed) and on
bpv-frontend's /cheque-signatures until the office ticks it signed.
See directives/cheque_signatures.md.

The cheque list is cheque_release_service._all_cheques() (PDC + CDC +
manual PDCs, hidden cheques left out), so the two features never disagree on
which cheques exist. The flag is keyed (kind, bpv_no, cheque_no) like
cheque_release, because editing a BPV re-inserts its lines.

A cheque counts as NOT signed when:
  * it has no cheque_signature row with signed = true, and
  * it is not already Released (pdc_status), Cleared (cdc_status) or released
    on the manager's link (cheque_release): money left the bank, so it was
    signed.
Existing cheques dated before 2026-12-19 were marked signed by
migrate_cheque_signature.py (the user's baseline).
"""

from datetime import date

from psycopg2.extras import execute_values

import db
from cheque_release_service import KINDS, _all_cheques, _norm, parse_cheque_date


def _signed_keys():
    return {(r['kind'], r['bpv_no'], r['cheque_no'])
            for r in db.q("SELECT kind, bpv_no, cheque_no FROM cheque_signature WHERE signed")}


def _paid_keys():
    """Cheques that already left the bank one way or another."""
    status = {
        'PDC': {r['cheque_no'] for r in db.q(
            "SELECT cheque_no FROM pdc_status WHERE status = 'Released'")},
        'CDC': {r['cheque_no'] for r in db.q(
            "SELECT cheque_no FROM cdc_status WHERE status = 'Cleared'")},
    }
    released = {(r['kind'], r['bpv_no'], r['cheque_no'])
                for r in db.q("SELECT kind, bpv_no, cheque_no FROM cheque_release WHERE released")}
    return status, released


def _manual_status():
    """Manual PDCs carry their own status column (the PDC page reads it)."""
    return {f"manual:{r['id']}" for r in db.q(
        "SELECT id FROM manual_pdc WHERE status = 'Released'")}


def unsigned():
    """Every cheque still waiting for the manager's signature, earliest cheque date first."""
    signed = _signed_keys()
    status, released = _paid_keys()
    manual_released = _manual_status()

    out = []
    for c in _all_cheques():
        key = (c['kind'], c['bpvNo'], c['chequeNo'])
        if key in signed or key in released:
            continue
        if c['chequeNo'] in status[c['kind']] or c['bpvNo'] in manual_released:
            continue
        out.append(c)
    out.sort(key=lambda c: (parse_cheque_date(c['chequeDate']) or date.max,
                            c['company'].lower(), c['chequeNo']))
    return out


def set_signed(items, signed):
    """Mark cheques signed (or not signed again). items: [{kind, bpvNo, chequeNo}].

    Refuses the whole batch if any cheque isn't one the trackers show.
    Returns how many were written.
    """
    keys = []
    for it in items or []:
        kind = _norm(it.get('kind')).upper()
        if kind not in KINDS:
            raise ValueError('kind must be PDC or CDC')
        keys.append((kind, _norm(it.get('bpvNo')), _norm(it.get('chequeNo'))))
    keys = list(dict.fromkeys(keys))
    if not keys:
        raise ValueError('No cheques given')

    known = {(c['kind'], c['bpvNo'], c['chequeNo']) for c in _all_cheques()}
    missing = [k for k in keys if k not in known]
    if missing:
        raise LookupError(f"Cheque not found: {missing[0][2]} (BPV {missing[0][1]})")

    signed = bool(signed)

    # One upsert for the batch, then signed_at stamped for the same keys in
    # the same transaction (never a per-row loop: the DB is in Frankfurt).
    def write(conn):
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO cheque_signature (kind, bpv_no, cheque_no, signed)
                VALUES %s
                ON CONFLICT (kind, bpv_no, cheque_no) DO UPDATE SET
                  signed     = EXCLUDED.signed,
                  updated_at = now()""",
                [(k[0], k[1], k[2], signed) for k in keys])
            cur.execute("""
                UPDATE cheque_signature
                   SET signed_at = CASE WHEN signed THEN now() END
                 WHERE (kind, bpv_no, cheque_no) IN (SELECT * FROM unnest(%s::text[], %s::text[], %s::text[]))""",
                ([k[0] for k in keys], [k[1] for k in keys], [k[2] for k in keys]))
        return len(keys)

    return db.transaction(write)
